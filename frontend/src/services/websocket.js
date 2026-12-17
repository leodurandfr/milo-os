// frontend/src/services/websocket.js
import { ref, computed, onMounted, onUnmounted } from 'vue';
import { logger } from '@/services/logger';
import { serverClock } from '@/services/serverClock';

/**
 * WebSocket singleton that reconnects with a jittered backoff, and reopens at
 * once a socket the browser closed while the tab was hidden.
 *
 * Wire format: { category, type, origin, data, timestamp } (built by
 * WsEvent.to_envelope() — backend/core/models/ws_events.py, one typed class
 * per (category, type) pair). Handlers are registered
 * centrally in App.vue via on()/parsedOn() and dispatch into Pinia stores —
 * components react to store state, never to raw events. parsedOn() validates
 * payloads against the Zod registry in @/schemas/ws.js before dispatching.
 *
 * Categories currently emitted by the backend, and the stores App.vue sends
 * them to (App.vue's tables are the authority; this is the map):
 *   system    → unifiedAudioStore (initial_state), systemStore
 *               (hostname_conflict_changed, notices_changed,
 *               power_requested), settingsStore
 *               (timezone_changed),
 *               App.vue's own banner (backend_error); ping is consumed
 *               internally as the keepalive
 *   source    → unifiedAudioStore + per-source stores (state, position,
 *               session_ended, storages_changed, cover_found, profiles_changed, favorite_*
 *               with data.source discriminator); error and error_cleared drive
 *               App.vue's banner
 *   volume    → unifiedAudioStore (volume_changed)
 *   routing   → multiroomStore (multiroom_* transition events), snapcastStore
 *               (calibration_*)
 *   multiroom → multiroomStore / equalizerStore (client_state_changed,
 *               zone_changed, pending_client_changed, equalizer_changed)
 *   equalizer → equalizerStore (state_changed, levels, enabled_changed,
 *               zone_enabled_changed)
 *   settings  → settingsStore / fanStore (settings.*_changed), macLinkStore
 *               (mac_calibration_*)
 *   programs  → updatesStore (program + satellite update progress/completion)
 *   network   → useNetwork's module singleton (status_changed) — the one
 *               consumer that is not a Pinia store
 */
class WebSocketSingleton {
  constructor() {
    this.socket = null;
    this.isConnected = ref(false);
    this.showDisconnectedBanner = ref(false);
    this.disconnectedBannerTimeout = null;
    this.hasEverConnected = false;
    this.hasEverClosed = false;
    this.eventHandlers = new Map();
    this.subscribers = new Set();
    this.visibilityHandler = null;
    this.lastPingTime = Date.now();
    this.pingCheckInterval = null;
    this.reconnectCallbacks = new Set();
    this.visibilityChangeCallbacks = new Set();
    this.reconnectAttempts = 0;
    this.reconnectTimer = null;
    this.maxReconnectDelay = 30000; // Max 30 seconds
    this.pingStaleMs = 90000; // 3x the backend keepalive interval (30s)
    this.disconnectedGraceMs = 2500; // see armDisconnectedBanner()
    this.serverClockStale = false;
  }

  addSubscriber(subscriberId) {
    this.subscribers.add(subscriberId);
    
    if (this.subscribers.size === 1) {
      this.createConnection();
    }
  }

  removeSubscriber(subscriberId) {
    this.subscribers.delete(subscriberId);

    if (this.subscribers.size === 0) {
      this.closeConnection(true); // Full cleanup because there are no more subscribers
    }
  }

  createConnection() {
    // Prevent overlapping connections (both OPEN and CONNECTING states)
    if (this.socket &&
        (this.socket.readyState === WebSocket.OPEN ||
         this.socket.readyState === WebSocket.CONNECTING)) {
      return;
    }
    this.clearReconnectTimer();

    // Before the first open, not in it: a first attempt that fails while the
    // document is hidden schedules no retry, and this listener is what
    // reconnects when the tab comes back — installed only on open, nothing
    // ever did, and the app sat on "connection unavailable" until a reload.
    this.setupVisibilityListener();

    // Automatic WebSocket URL configuration
    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const host = window.location.hostname;

    let wsUrl;
    // In DEV mode, connect directly to the backend on port 8000
    if (import.meta.env.DEV && (host === 'localhost' || host === '127.0.0.1')) {
      wsUrl = `${protocol}//${host}:8000/ws`;
    } else if (host === 'milo.local' || host.endsWith('.local')) {
      wsUrl = `${protocol}//${host}/ws`;
    } else {
      const port = window.location.port || (window.location.protocol === 'https:' ? 443 : 80);
      wsUrl = `${protocol}//${host}:${port}/ws`;
    }

    logger.info('websocket', `Connecting to ${wsUrl}`);
    const socket = new WebSocket(wsUrl);
    this.socket = socket;

    socket.onopen = () => {
      if (this.socket !== socket) return;

      // isConnected starts false, so it can't distinguish the first connection
      // of a page load from a real reconnection — hasEverConnected can. A first
      // connection that follows a failed attempt counts too, visible or not: the
      // page loaded before the backend answered (the kiosk after a reboot), and
      // what App.vue fetched meanwhile is stale or missing.
      const wasReconnecting = this.hasEverConnected || this.hasEverClosed;
      this.hasEverConnected = true;
      this.isConnected.value = true;
      this.clearDisconnectedBanner();
      this.lastPingTime = Date.now();
      this.reconnectAttempts = 0; // Reset backoff counter on successful connection
      this.startPingCheck();
      // The server may be on another clock now (restarted, stepped by NTP):
      // its first envelope starts the estimate again — not this open, or the
      // playhead would be read on this client's clock until it arrives.
      this.serverClockStale = true;

      // Send ready signal to request initial state
      if (socket.readyState === WebSocket.OPEN) {
        socket.send(JSON.stringify({ type: "ready" }));
      }

      if (wasReconnecting) {
        logger.info('websocket', 'Reconnected - state sync requested');
        // Notify subscribers that a reconnection occurred
        this.notifyReconnect();
      } else {
        logger.info('websocket', 'Connected - initial state requested');
      }
    };

    socket.onmessage = (event) => {
      try {
        const message = JSON.parse(event.data);
        this.handleMessage(message);
      } catch (error) {
        logger.error('websocket', 'Message parse error', { error: error.message });
      }
    };

    socket.onclose = () => {
      if (this.socket && this.socket !== socket) return;

      this.isConnected.value = false;
      this.hasEverClosed = true;
      this.socket = null;
      this.armDisconnectedBanner();
      logger.info('websocket', 'Disconnected');

      // Auto-reconnect only if the tab is visible
      if (this.subscribers.size > 0 && !document.hidden) {
        // Exponential backoff: 1s, 2s, 4s, 8s, 16s, up to 30s max — jittered,
        // so the clients of a backend that restarts do not all come back on
        // the same tick.
        this.reconnectAttempts++;
        const delay = Math.round(Math.min(
          1000 * Math.pow(2, this.reconnectAttempts - 1),
          this.maxReconnectDelay
        ) * (0.75 + Math.random() * 0.5));
        logger.info('websocket', `Reconnecting in ${delay}ms (attempt ${this.reconnectAttempts})`);
        this.reconnectTimer = setTimeout(() => {
          this.reconnectTimer = null;
          this.createConnection();
        }, delay);
      }
    };

    socket.onerror = (error) => {
      logger.error('websocket', 'Connection error', { error });
    };
  }

  clearReconnectTimer() {
    if (this.reconnectTimer) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
  }

  closeConnection(fullCleanup = false) {
    if (this.socket) {
      this.socket.close();
      this.socket = null;
    }
    this.isConnected.value = false;
    this.stopPingCheck();

    // Only clear handlers if this is a full cleanup (no more subscribers)
    if (fullCleanup) {
      // A pending backoff would open a socket nobody listens to any more
      this.clearReconnectTimer();
      this.eventHandlers.clear();
      this.removeVisibilityListener();
      this.clearDisconnectedBanner();
    }
  }

  /**
   * Arm the "connection lost" banner on a grace delay.
   *
   * The banner states that the connection is lost, which is not the same thing
   * as the socket being momentarily closed: iOS suspends the process and kills
   * the socket on every backgrounding, and the visibility handler below reopens
   * one ~100 ms later. Bound to the raw isConnected, the banner therefore blinked
   * on every return to the app — on iOS, in Safari and in the Mac app alike.
   *
   * Armed only while the document is visible, and re-armed when it becomes
   * visible again: a timer left running across a suspension expires the instant
   * the process resumes, which is the flash itself rather than a fix for it.
   */
  armDisconnectedBanner() {
    if (this.disconnectedBannerTimeout || this.showDisconnectedBanner.value) return;
    if (document.hidden) return;
    // A close event is dispatched after close() returns, so a teardown's
    // clearDisconnectedBanner() runs first and this call is what lands last:
    // without the guard it latches a banner nobody can clear any more
    if (this.subscribers.size === 0) return;

    this.disconnectedBannerTimeout = setTimeout(() => {
      this.disconnectedBannerTimeout = null;
      if (!this.isConnected.value) {
        this.showDisconnectedBanner.value = true;
      }
    }, this.disconnectedGraceMs);
  }

  clearDisconnectedBanner() {
    if (this.disconnectedBannerTimeout) {
      clearTimeout(this.disconnectedBannerTimeout);
      this.disconnectedBannerTimeout = null;
    }
    this.showDisconnectedBanner.value = false;
  }

  setupVisibilityListener() {
    if (this.visibilityHandler) return;

    this.visibilityHandler = () => {
      if (document.hidden) {
        // Nobody is looking, and a banner timer left armed would expire the
        // instant the process resumes. The return path below re-arms it if the
        // socket is still down by then.
        this.clearDisconnectedBanner();
        return;
      }

      if (this.subscribers.size === 0) return;

      // A socket killed while the app was backgrounded closed with the document
      // hidden, so it armed nothing — the grace delay starts here instead
      if (!this.isConnected.value) this.armDisconnectedBanner();

      // readyState can still report OPEN on a dead connection after system
      // sleep or tab suspension; trust the keepalive age instead and force
      // a clean reconnect (onclose reschedules, onopen re-requests state)
      if (this.socket?.readyState === WebSocket.OPEN &&
          Date.now() - this.lastPingTime > this.pingStaleMs) {
        logger.warn('websocket', 'Tab visible - stale connection, forcing reconnect');
        this.closeConnection();
        return;
      }

      if (this.socket?.readyState === WebSocket.OPEN) {
        // Socket is open and alive: the deltas missed while hidden are healed
        // by App.vue's resyncStores(), the one recipe that describes what the
        // stores hold. This layer only reports that the tab came back.
        logger.debug('websocket', 'Tab visible - notifying subscribers');
        this.notifyVisibilityChange();
      } else {
        // Socket is closed - trigger reconnection
        logger.info('websocket', 'Tab visible - socket closed, reconnecting');
        this.createConnection();
      }
    };

    document.addEventListener('visibilitychange', this.visibilityHandler, { passive: true });
  }
  
  removeVisibilityListener() {
    if (this.visibilityHandler) {
      document.removeEventListener('visibilitychange', this.visibilityHandler);
      this.visibilityHandler = null;
    }
  }

  startPingCheck() {
    if (this.pingCheckInterval) {
      clearInterval(this.pingCheckInterval);
    }

    this.pingCheckInterval = setInterval(() => {
      const timeSinceLastPing = Date.now() - this.lastPingTime;

      // If the keepalive went stale, reconnect
      if (timeSinceLastPing > this.pingStaleMs && !document.hidden) {
        logger.warn('websocket', 'Ping timeout, reconnecting...');
        this.closeConnection();
        // onclose handler will reconnect with exponential backoff
      }
    }, 60000);
  }

  stopPingCheck() {
    if (this.pingCheckInterval) {
      clearInterval(this.pingCheckInterval);
      this.pingCheckInterval = null;
    }
  }

  notifyReconnect() {
    this.reconnectCallbacks.forEach(callback => {
      try {
        callback();
      } catch (error) {
        logger.error('websocket', 'Reconnect callback error', { error: error.message });
      }
    });
  }

  onReconnect(callback) {
    this.reconnectCallbacks.add(callback);
    return () => {
      this.reconnectCallbacks.delete(callback);
    };
  }

  onVisibilityChange(callback) {
    this.visibilityChangeCallbacks.add(callback);
    return () => {
      this.visibilityChangeCallbacks.delete(callback);
    };
  }

  notifyVisibilityChange() {
    this.visibilityChangeCallbacks.forEach(callback => {
      try {
        callback();
      } catch (error) {
        logger.error('websocket', 'Visibility callback error', { error: error.message });
      }
    });
  }

  handleMessage(message) {
    // Validate message structure
    if (!message || typeof message !== 'object') {
      logger.warn('websocket', 'Invalid message format (not an object)');
      return;
    }

    if (!message.category || typeof message.category !== 'string') {
      logger.warn('websocket', 'Missing or invalid message.category', { message });
      return;
    }

    if (!message.type || typeof message.type !== 'string') {
      logger.warn('websocket', 'Missing or invalid message.type', { message });
      return;
    }

    // Before anything reads it: the anchor this envelope carries and the
    // clock it is read against move together.
    if (this.serverClockStale) {
      serverClock.reset();
      this.serverClockStale = false;
    }
    serverClock.note(message.timestamp, Date.now());

    // Keepalive ping: refresh liveness timestamp and skip handler dispatch
    if (message.category === 'system' && message.type === 'ping') {
      this.lastPingTime = Date.now();
      return;
    }

    const eventKey = `${message.category}.${message.type}`;
    const handlers = this.eventHandlers.get(eventKey);

    // Log received events (except the keepalive ping)
    if (message.type !== 'ping') {
      logger.ws('received', eventKey, message.data);
    }

    if (handlers) {
      handlers.forEach(callback => {
        try {
          callback(message);
        } catch (error) {
          logger.error('websocket', `Callback error for ${eventKey}`, { error: error.message });
        }
      });
    }
  }

  on(category, type, callback) {
    const eventKey = `${category}.${type}`;

    if (!this.eventHandlers.has(eventKey)) {
      this.eventHandlers.set(eventKey, new Set());
    }

    this.eventHandlers.get(eventKey).add(callback);

    return () => {
      const handlers = this.eventHandlers.get(eventKey);
      if (handlers) {
        handlers.delete(callback);
        if (handlers.size === 0) {
          this.eventHandlers.delete(eventKey);
        }
      }
    };
  }

  /**
   * Subscribe with Zod schema validation on `event.data`.
   *
   * On success, the callback receives `(payload, event)` where `payload` is
   * the validated (and possibly coerced) `event.data`. On validation failure,
   * a warning is logged and the callback is STILL invoked with the raw
   * `event.data` (tolerant fallback) — the runtime must never break on
   * payload drift; the warning surfaces the bug to the dev cycle.
   */
  parsedOn(category, type, schema, callback) {
    const eventKey = `${category}.${type}`;
    const wrapped = (event) => {
      const result = schema.safeParse(event.data);
      if (result.success) {
        callback(result.data, event);
      } else {
        logger.warn('websocket', `Schema validation failed for ${eventKey}`, {
          issues: result.error.issues,
        });
        callback(event.data, event);
      }
    };
    return this.on(category, type, wrapped);
  }
}

// Global singleton instance
const wsInstance = new WebSocketSingleton();

/**
 * WebSocket composable
 */
export default function useWebSocket() {
  const subscriberId = Symbol('WebSocketSubscriber');
  const cleanupFunctions = [];

  onMounted(() => {
    wsInstance.addSubscriber(subscriberId);
  });

  onUnmounted(() => {
    cleanupFunctions.forEach(cleanup => cleanup());
    cleanupFunctions.length = 0;
    wsInstance.removeSubscriber(subscriberId);
  });

  function on(category, type, callback) {
    const cleanup = wsInstance.on(category, type, callback);
    cleanupFunctions.push(cleanup);
    return cleanup;
  }

  function parsedOn(category, type, schema, callback) {
    const cleanup = wsInstance.parsedOn(category, type, schema, callback);
    cleanupFunctions.push(cleanup);
    return cleanup;
  }

  function onReconnect(callback) {
    const cleanup = wsInstance.onReconnect(callback);
    cleanupFunctions.push(cleanup);
    return cleanup;
  }

  function onVisibilityChange(callback) {
    const cleanup = wsInstance.onVisibilityChange(callback);
    cleanupFunctions.push(cleanup);
    return cleanup;
  }

  return {
    showDisconnectedBanner: computed(() => wsInstance.showDisconnectedBanner.value),
    on,
    parsedOn,
    onReconnect,
    onVisibilityChange
  };
}

// Debug for development
if (import.meta.env.DEV) {
  window.wsDebug = () => {
    logger.debug('websocket', 'WebSocket Debug', {
      subscribers: wsInstance.subscribers.size,
      connected: wsInstance.isConnected.value,
      eventTypes: Array.from(wsInstance.eventHandlers.keys()),
      url: wsInstance.socket?.url,
      tabHidden: document.hidden
    });
  };
}