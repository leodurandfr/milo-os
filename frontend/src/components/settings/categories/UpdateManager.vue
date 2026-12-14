<!-- frontend/src/components/settings/categories/UpdateManager.vue -->
<template>
  <SectionStack>
    <MessageContent v-if="localProgramsError" icon="downloadSimple" :title="t('updates.errorTitle')"
      :details="t('updates.error')" :cta-label="t('updates.retry')" :cta-click="() => loadLocalPrograms()" />

    <template v-else>
      <!-- The operating system and the individual programs share one card:
           a divider tells the two groups apart. -->
      <SectionCard>
        <div class="update-groups">
          <template v-if="localProgramsLoading || localPrograms.milo">
            <div class="update-group">
              <h2 class="heading-2">{{ t('updates.osTitle') }}</h2>
              <!-- Shown only alongside the button, because it describes what pressing
                   it does: one Milō update carries the whole validated set, and the
                   satellites with it — but only say so where there are any. -->
              <p v-if="!localProgramsLoading && miloAction === 'update' && !isLocalUpdateCompleted('milo')"
                class="text-body-medium section-note">
                {{ t('updates.dependenciesHint') }}
                <template v-if="anticipatedSatellites.length"> {{ t('updates.clientsHint') }}</template>
              </p>
              <div class="crossfade-wrapper">
                <Transition name="reveal">
                  <div v-if="localProgramsLoading" key="skeleton" class="programs-list">
                    <div class="program-item-skeleton">
                      <div class="skeleton-icon shimmer"></div>
                      <div class="skeleton-text shimmer skeleton-name"></div>
                      <div class="skeleton-text shimmer skeleton-version"></div>
                      <div class="skeleton-button shimmer heading-4" aria-hidden="true">{{ t('updates.upToDate') }}</div>
                    </div>
                  </div>

                  <div v-else key="content" class="programs-list">
                    <div class="program-item">
                      <div class="program-info">
                        <AppIcon :name="getProgramIcon('milo')" :size="48" class="program-icon" />
                        <span class="program-name heading-4">{{ localPrograms.milo.name }}</span>
                        <span class="program-version text-mono-medium">
                          milo {{ miloVersion }}
                          <template
                            v-if="miloAction === 'update' && !isLocalUpdateCompleted('milo')">
                            <span class="version-new">> {{ stripTagPrefix(localPrograms.milo.latest?.tag_name) }}</span>
                          </template>
                        </span>
                        <!-- GitHub was not reached: nothing is offered because
                             nothing was asked, which is not up to date. -->
                        <div v-if="miloAction === 'checkFailed'" class="program-failure">
                          <span class="text-body-small failure-cause">{{ t('updates.checkFailed') }}</span>
                        </div>
                        <!-- The channel published a release this unit will not
                             install: no key it trusts signed it, or going back
                             to it would set the data aside. -->
                        <div v-if="miloRefusalCause" class="program-failure">
                          <span class="text-body-small failure-cause">
                            {{ t(miloRefusalCause, { version: stripTagPrefix(localPrograms.milo.latest?.tag_name) }) }}
                          </span>
                        </div>
                        <!-- The last update, put back by the unit itself: drawn
                             as a satellite's failed push is. -->
                        <div v-if="miloFailureShown" class="program-failure">
                          <span v-if="miloFailureCause" class="text-body-small failure-cause">
                            {{ miloFailureCause }}
                          </span>
                          <span v-if="miloUpdateFailure.detail" class="text-mono-small failure-detail">
                            {{ miloUpdateFailure.detail }}
                          </span>
                        </div>
                      </div>

                      <div class="program-actions">
                        <template v-if="isLocalUpdating('milo') || (miloAction === 'update' && canUpdateLocal('milo') && !isLocalUpdateCompleted('milo'))">
                          <Button size="small" variant="brand" class="program-button action-wide"
                            :loading="isLocalUpdating('milo')"
                            @click="startLocalUpdate('milo')"
                            :disabled="isLocalUpdateBusy() || isAnySatelliteUpdating()">
                            {{ miloButtonLabel }}
                          </Button>
                          <IconButton :icon="miloButtonIcon" variant="brand" size="small"
                            class="action-compact row-icon-button" :aria-label="miloButtonLabel"
                            :loading="isLocalUpdating('milo')"
                            @click="startLocalUpdate('milo')"
                            :disabled="isLocalUpdateBusy() || isAnySatelliteUpdating()" />
                        </template>
                        <template v-else-if="miloAction === 'checkFailed'">
                          <Button size="small" variant="control" class="program-button action-wide"
                            :loading="rechecking" :disabled="rechecking" @click="recheck">
                            {{ t('updates.retry') }}
                          </Button>
                          <IconButton icon="arrowClockwise" variant="control" size="small"
                            class="action-compact row-icon-button" :aria-label="t('updates.retry')"
                            :loading="rechecking" :disabled="rechecking" @click="recheck" />
                        </template>
                        <Button v-else size="small" variant="control" class="program-button btn-up-to-date" disabled>
                          {{ miloStatusLabel }}
                        </Button>
                      </div>
                    </div>
                  </div>
                </Transition>
              </div>
            </div>

            <div class="section-divider"></div>
          </template>

          <!-- The individual programs — a maintainer surface. -->
          <div class="update-group">
            <h2 class="heading-2">{{ t('updates.programsTitle') }}</h2>
            <div class="crossfade-wrapper">
              <Transition name="reveal">
                <div v-if="localProgramsLoading" key="skeleton" class="programs-list">
                  <div v-for="n in enabledProgramCount" :key="n" class="program-item-skeleton">
                    <div class="skeleton-icon shimmer"></div>
                    <div class="skeleton-text shimmer skeleton-name"></div>
                    <div class="skeleton-text shimmer skeleton-version"></div>
                    <div class="skeleton-button shimmer heading-4" aria-hidden="true">{{ t('updates.upToDate') }}</div>
                  </div>
                </div>

                <div v-else key="content" class="programs-list">
                  <template v-for="(program, key) in localPrograms" :key="key">
                    <div v-if="key !== 'milo' && isProgramEnabled(key)" class="program-item">
                      <div class="program-info">
                        <AppIcon :name="getProgramIcon(key)" :size="48" class="program-icon" />
                        <span class="program-name heading-4">{{ getProgramDisplayName(program, key) }}</span>
                        <span class="program-version text-mono-medium">
                          {{ getVersionLabel(key) }} {{ installedLabel(program) }}
                          <span v-if="rows[key].update" class="version-new">> {{ rows[key].update.version }}</span>
                        </span>
                        <div v-if="rows[key].checkFailed" class="program-failure">
                          <span class="text-body-small failure-cause">{{ t('updates.checkFailed') }}</span>
                        </div>
                        <!-- The last install that did not take, in its own words. -->
                        <div v-if="localFailureShown(key) && localUpdateFailure(key).error" class="program-failure">
                          <span class="text-mono-small failure-detail">{{ localUpdateFailure(key).error }}</span>
                        </div>
                      </div>

                      <div class="program-actions">
                        <!-- While an install runs there is one button, and it is the
                             one that was pressed: it keeps its own label and colour
                             rather than being joined by a second, still-clickable
                             one the backend would refuse. -->
                        <!-- Each action comes twice: a labelled button, and in the
                             mobile layout an icon on the row's own line. -->
                        <template v-if="isLocalUpdating(key)">
                          <Button size="small" :variant="isFromMenu(key) ? 'control' : 'brand'"
                            class="program-button action-wide" loading disabled>
                            {{ runningLabel(key) }}
                          </Button>
                          <IconButton :icon="isFromMenu(key) ? 'clockCounterClockwise' : 'downloadSimple'"
                            :variant="isFromMenu(key) ? 'control' : 'brand'" size="small"
                            class="action-compact row-icon-button" :aria-label="runningLabel(key)" loading disabled />
                        </template>
                        <template v-else>
                          <!-- Every other release the unit may move to: the ones
                               past the manifest, and the manifest's own while a
                               trial runs. First, so that the row's rightmost
                               button is the one that moves forward. -->
                          <Dropdown v-if="rows[key].choices.length && canUpdateLocal(key)"
                            :options="rows[key].choices" :disabled="isLocalUpdateBusy()" placement="top-end"
                            :title="t('updates.releases')"
                            @change="version => installVersion(key, version)">
                            <template #trigger="{ toggle, disabled }">
                              <IconButton icon="clockCounterClockwise" variant="control" size="small" class="row-icon-button"
                                :aria-label="t('updates.changeVersion')" :disabled="disabled"
                                @click="toggle" />
                            </template>
                          </Dropdown>
                          <!-- After an install that did not take, the press is a
                               retry of what was asked — while the row still offers
                               one: an install that landed and whose service did not
                               start again has nothing left to retry. -->
                          <template v-if="retryShown(key)">
                            <Button size="small" variant="brand" class="program-button action-wide"
                              @click="retryLocal(key)" :disabled="isLocalUpdateBusy()">
                              {{ t('updates.retry') }}
                            </Button>
                            <IconButton icon="arrowClockwise" variant="brand" size="small"
                              class="action-compact row-icon-button" :aria-label="t('updates.retry')"
                              @click="retryLocal(key)" :disabled="isLocalUpdateBusy()" />
                          </template>
                          <!-- One button for both kinds of update: the manifest's
                               version, and what upstream published past it. Which
                               one it is comes from the backend, never from a
                               comparison here. -->
                          <template v-else-if="rows[key].update && canUpdateLocal(key)">
                            <Button size="small" variant="brand" class="program-button action-wide"
                              @click="startLocalUpdate(key, rows[key].update.target)"
                              :disabled="isLocalUpdateBusy()">
                              {{ t('updates.update') }}
                            </Button>
                            <IconButton icon="downloadSimple" variant="brand" size="small"
                              class="action-compact row-icon-button" :aria-label="t('updates.update')"
                              @click="startLocalUpdate(key, rows[key].update.target)"
                              :disabled="isLocalUpdateBusy()" />
                          </template>
                          <!-- Up to date is an answer GitHub gave: a check that
                               did not reach it offers the check again instead. -->
                          <template v-else-if="!rows[key].update && rows[key].checkFailed">
                            <Button size="small" variant="control" class="program-button action-wide"
                              :loading="rechecking" :disabled="rechecking" @click="recheck">
                              {{ t('updates.retry') }}
                            </Button>
                            <IconButton icon="arrowClockwise" variant="control" size="small"
                              class="action-compact row-icon-button" :aria-label="t('updates.retry')"
                              :loading="rechecking" :disabled="rechecking" @click="recheck" />
                          </template>
                          <Button v-else-if="!rows[key].update"
                            size="small" variant="control" class="program-button btn-up-to-date" disabled>
                            {{ t('updates.upToDate') }}
                          </Button>
                        </template>
                      </div>
                    </div>
                  </template>
                </div>
              </Transition>
            </div>
          </div>
        </div>
      </SectionCard>

      <!-- Section 3: Satellite Programs (error) -->
      <SectionCard v-if="isMultiroomEnabled && satellitesError"
        :title="t('updates.satelliteProgramsTitle')">
        <NoticeBox>{{ t('updates.errorDetectingSatellites') }}</NoticeBox>
        <Button variant="control" size="medium" @click="loadSatellites">{{ t('updates.retry') }}</Button>
      </SectionCard>

      <!-- Section 3: Satellite Programs (one section per anticipated client, crossfade skeleton → content) -->
      <template v-if="isMultiroomEnabled && !satellitesError">
        <SectionCard v-for="client in anticipatedSatellites" :key="client.mac_id">
          <template #header>
            <h2 class="heading-2">{{ t('updates.satelliteSectionTitle') }} <span class="satellite-name">·&nbsp;{{
              client.name || client.mac_id }}</span></h2>
          </template>
          <div class="crossfade-wrapper">
            <Transition name="reveal">
              <div v-if="!satelliteByMacId[client.mac_id] && isSatelliteLoading(client.mac_id)" key="skeleton"
                class="programs-list">
                <div class="program-item-skeleton">
                  <div class="skeleton-icon shimmer"></div>
                  <div class="skeleton-text shimmer skeleton-name"></div>
                  <div class="skeleton-text shimmer skeleton-version"></div>
                  <div class="skeleton-button shimmer heading-4" aria-hidden="true">{{ t('updates.upToDate') }}</div>
                </div>
                <div class="program-item-skeleton">
                  <div class="skeleton-icon shimmer"></div>
                  <div class="skeleton-text shimmer skeleton-name"></div>
                  <div class="skeleton-text shimmer skeleton-version"></div>
                  <div class="skeleton-button shimmer heading-4" aria-hidden="true">{{ t('updates.upToDate') }}</div>
                </div>
                <div class="program-item-skeleton">
                  <div class="skeleton-icon shimmer"></div>
                  <div class="skeleton-text shimmer skeleton-name"></div>
                  <div class="skeleton-text shimmer skeleton-version"></div>
                  <div class="skeleton-button shimmer heading-4" aria-hidden="true">{{ t('updates.upToDate') }}</div>
                </div>
              </div>

              <div v-else-if="satelliteByMacId[client.mac_id]" key="content" class="programs-list">
                <!-- Milo Client row -->
                <div class="program-item">
                  <div class="program-info">
                    <AppIcon name="milo-client" :size="48" class="program-icon" />
                    <span class="program-name heading-4">Milō Client</span>
                    <!-- A satellite carries the version string the server showed for itself
                         when it pushed: both halves ship from one commit, so there is no third
                         thing it could be. That is why this prints under `milo` and not
                         `milo-client`, and why it goes through the same `stripTagPrefix` as the
                         server's own row — the two have to stay character for character alike,
                         so neither may be formatted alone. What decides whether the button
                         lights is a value the row never prints: the payload fingerprint,
                         compared on the backend. -->
                    <span class="program-version text-mono-medium">
                      milo {{ stripTagPrefix(satelliteByMacId[client.mac_id].app_version) || t('updates.notAvailable') }}
                      <template
                        v-if="satelliteByMacId[client.mac_id].app_update_available && !isSatelliteAppUpdateCompleted(client.mac_id)">
                        <span class="version-new">> {{ stripTagPrefix(satelliteByMacId[client.mac_id].server_version) }}</span>
                      </template>
                    </span>
                    <!-- The last push it did not take: the cause in words, and
                         under it the satellite's own error line, verbatim. -->
                    <div v-if="appFailureShown(client.mac_id)" class="program-failure">
                      <span v-if="appFailureCause(client.mac_id)" class="text-body-small failure-cause">
                        {{ appFailureCause(client.mac_id) }}
                      </span>
                      <span v-if="satelliteAppFailure(client.mac_id).detail" class="text-mono-small failure-detail">
                        {{ satelliteAppFailure(client.mac_id).detail }}
                      </span>
                    </div>
                  </div>

                  <div class="program-actions">
                    <!-- Retry is the row's update, offered even to a satellite that
                         does not answer: the push is what finds out. -->
                    <template v-if="isSatelliteAppUpdating(client.mac_id) || satelliteAppFailure(client.mac_id) || (satelliteByMacId[client.mac_id].app_update_available && satelliteByMacId[client.mac_id].online && !isSatelliteAppUpdateCompleted(client.mac_id))">
                      <Button size="small" variant="brand" class="program-button action-wide"
                        :loading="isSatelliteAppUpdating(client.mac_id)"
                        @click="startSatelliteAppUpdate(client.mac_id)"
                        :disabled="isMiloUpdating() || isSatelliteAppBlocked(client.mac_id)">
                        {{ appButtonLabel(client.mac_id) }}
                      </Button>
                      <IconButton :icon="appFailureShown(client.mac_id) ? 'arrowClockwise' : 'downloadSimple'" variant="brand" size="small"
                        class="action-compact row-icon-button" :aria-label="appButtonLabel(client.mac_id)"
                        :loading="isSatelliteAppUpdating(client.mac_id)"
                        @click="startSatelliteAppUpdate(client.mac_id)"
                        :disabled="isMiloUpdating() || isSatelliteAppBlocked(client.mac_id)" />
                    </template>
                    <Button v-else size="small" variant="control" class="program-button btn-up-to-date" disabled>
                      {{ t('updates.upToDate') }}
                    </Button>
                  </div>
                </div>

                <!-- Listed only for the app push it did not take: nothing is
                     known of its other two programs. -->
                <p v-if="!satelliteByMacId[client.mac_id].online" class="text-body-medium section-note">
                  {{ t('multiroom.offline') }}
                </p>

                <!-- Snapclient row -->
                <div v-if="satelliteByMacId[client.mac_id].online" class="program-item">
                  <div class="program-info">
                    <AppIcon name="multiroom" :size="48" class="program-icon" />
                    <span class="program-name heading-4">{{ t('audioSources.multiroom') }}</span>
                    <span class="program-version text-mono-medium">
                      snapclient {{ satelliteByMacId[client.mac_id].snapclient_version || t('updates.notAvailable') }}
                      <template
                        v-if="satelliteByMacId[client.mac_id].update_available && !isSatelliteUpdateCompleted(client.mac_id)">
                        <span class="version-new">> {{ satelliteByMacId[client.mac_id].latest_version }}</span>
                      </template>
                    </span>
                    <div v-if="satelliteByMacId[client.mac_id].check_failed" class="program-failure">
                      <span class="text-body-small failure-cause">{{ t('updates.checkFailed') }}</span>
                    </div>
                    <div v-if="shownFailure(satelliteUpdateFailure(client.mac_id), isSatelliteUpdating(client.mac_id))"
                      class="program-failure">
                      <span v-if="failureCause(satelliteUpdateFailure(client.mac_id))" class="text-body-small failure-cause">
                        {{ failureCause(satelliteUpdateFailure(client.mac_id)) }}
                      </span>
                      <span v-if="satelliteUpdateFailure(client.mac_id).detail" class="text-mono-small failure-detail">
                        {{ satelliteUpdateFailure(client.mac_id).detail }}
                      </span>
                    </div>
                  </div>

                  <div class="program-actions">
                    <template v-if="isSatelliteUpdating(client.mac_id) || (satelliteByMacId[client.mac_id].update_available && satelliteByMacId[client.mac_id].online && !isSatelliteUpdateCompleted(client.mac_id))">
                      <Button size="small" variant="brand" class="program-button action-wide"
                        :loading="isSatelliteUpdating(client.mac_id)"
                        @click="startSatelliteUpdate(client.mac_id)"
                        :disabled="isMiloUpdating() || isSatelliteBusy(client.mac_id)">
                        {{ programButtonLabel(satelliteUpdateFailure(client.mac_id), isSatelliteUpdating(client.mac_id)) }}
                      </Button>
                      <IconButton :icon="shownFailure(satelliteUpdateFailure(client.mac_id), isSatelliteUpdating(client.mac_id)) ? 'arrowClockwise' : 'downloadSimple'"
                        variant="brand" size="small"
                        class="action-compact row-icon-button" :aria-label="programButtonLabel(satelliteUpdateFailure(client.mac_id), isSatelliteUpdating(client.mac_id))"
                        :loading="isSatelliteUpdating(client.mac_id)"
                        @click="startSatelliteUpdate(client.mac_id)"
                        :disabled="isMiloUpdating() || isSatelliteBusy(client.mac_id)" />
                    </template>
                    <!-- Up to date is an answer GitHub gave, as on the local rows: a
                         check that did not reach it offers the check again. -->
                    <template v-else-if="satelliteByMacId[client.mac_id].check_failed">
                      <Button size="small" variant="control" class="program-button action-wide"
                        :loading="rechecking" :disabled="rechecking" @click="recheck">
                        {{ t('updates.retry') }}
                      </Button>
                      <IconButton icon="arrowClockwise" variant="control" size="small"
                        class="action-compact row-icon-button" :aria-label="t('updates.retry')"
                        :loading="rechecking" :disabled="rechecking" @click="recheck" />
                    </template>
                    <Button v-else size="small" variant="control" class="program-button btn-up-to-date" disabled>
                      {{ t('updates.upToDate') }}
                    </Button>
                  </div>
                </div>

                <!-- CamillaDSP row -->
                <div v-if="satelliteByMacId[client.mac_id].online" class="program-item">
                  <div class="program-info">
                    <AppIcon name="equalizer" :size="48" class="program-icon" />
                    <span class="program-name heading-4">{{ t('equalizer.title') }}</span>
                    <span class="program-version text-mono-medium">
                      camilladsp {{ satelliteByMacId[client.mac_id].camilladsp_version || t('updates.notAvailable') }}
                      <template
                        v-if="satelliteByMacId[client.mac_id].camilladsp_update_available && !isSatelliteCamillaUpdateCompleted(client.mac_id)">
                        <span class="version-new">> {{ satelliteByMacId[client.mac_id].camilladsp_latest_version }}</span>
                      </template>
                    </span>
                    <div v-if="satelliteByMacId[client.mac_id].camilladsp_check_failed" class="program-failure">
                      <span class="text-body-small failure-cause">{{ t('updates.checkFailed') }}</span>
                    </div>
                    <div v-if="shownFailure(satelliteCamillaFailure(client.mac_id), isSatelliteCamillaUpdating(client.mac_id))"
                      class="program-failure">
                      <span v-if="failureCause(satelliteCamillaFailure(client.mac_id))" class="text-body-small failure-cause">
                        {{ failureCause(satelliteCamillaFailure(client.mac_id)) }}
                      </span>
                      <span v-if="satelliteCamillaFailure(client.mac_id).detail" class="text-mono-small failure-detail">
                        {{ satelliteCamillaFailure(client.mac_id).detail }}
                      </span>
                    </div>
                  </div>

                  <div class="program-actions">
                    <template v-if="isSatelliteCamillaUpdating(client.mac_id) || (satelliteByMacId[client.mac_id].camilladsp_update_available && satelliteByMacId[client.mac_id].online && !isSatelliteCamillaUpdateCompleted(client.mac_id))">
                      <Button size="small" variant="brand" class="program-button action-wide"
                        :loading="isSatelliteCamillaUpdating(client.mac_id)"
                        @click="startSatelliteCamillaUpdate(client.mac_id)"
                        :disabled="isMiloUpdating() || isSatelliteBusy(client.mac_id)">
                        {{ programButtonLabel(satelliteCamillaFailure(client.mac_id), isSatelliteCamillaUpdating(client.mac_id)) }}
                      </Button>
                      <IconButton :icon="shownFailure(satelliteCamillaFailure(client.mac_id), isSatelliteCamillaUpdating(client.mac_id)) ? 'arrowClockwise' : 'downloadSimple'"
                        variant="brand" size="small"
                        class="action-compact row-icon-button" :aria-label="programButtonLabel(satelliteCamillaFailure(client.mac_id), isSatelliteCamillaUpdating(client.mac_id))"
                        :loading="isSatelliteCamillaUpdating(client.mac_id)"
                        @click="startSatelliteCamillaUpdate(client.mac_id)"
                        :disabled="isMiloUpdating() || isSatelliteBusy(client.mac_id)" />
                    </template>
                    <template v-else-if="satelliteByMacId[client.mac_id].camilladsp_check_failed">
                      <Button size="small" variant="control" class="program-button action-wide"
                        :loading="rechecking" :disabled="rechecking" @click="recheck">
                        {{ t('updates.retry') }}
                      </Button>
                      <IconButton icon="arrowClockwise" variant="control" size="small"
                        class="action-compact row-icon-button" :aria-label="t('updates.retry')"
                        :loading="rechecking" :disabled="rechecking" @click="recheck" />
                    </template>
                    <Button v-else size="small" variant="control" class="program-button btn-up-to-date" disabled>
                      {{ t('updates.upToDate') }}
                    </Button>
                  </div>
                </div>
              </div>

              <!-- Snapcast still sees it, its own API does not answer. Said in
                   words: a skeleton here waits for a fetch nobody will make. -->
              <div v-else key="unreachable" class="programs-list">
                <p class="text-body-medium section-note">{{ t('multiroom.offline') }}</p>
              </div>
            </Transition>
          </div>
        </SectionCard>
      </template>
    </template>

    <SettingsRefusal :detail="startRefusal">{{ t('settings.actionFailed') }}</SettingsRefusal>
    <SettingsRefusal :detail="recheckRefusal">{{ t('settings.actionFailed') }}</SettingsRefusal>
  </SectionStack>
</template>

<script setup>
import { ref, computed, watch, onMounted } from 'vue';
import { storeToRefs } from 'pinia';
import Button from '@/components/ui/Button.vue';
import IconButton from '@/components/ui/IconButton.vue';
import Dropdown from '@/components/ui/Dropdown.vue';
import AppIcon from '@/components/ui/AppIcon.vue';
import { useI18n } from '@/services/i18n';
import { useUnifiedAudioStore } from '@/stores/unifiedAudioStore';
import { useMultiroomStore } from '@/stores/multiroomStore';
import { useSettingsStore } from '@/stores/settingsStore';
import { useUpdatesStore } from '@/stores/updatesStore';
import SectionStack from '@/components/ui/SectionStack.vue';
import SectionCard from '@/components/ui/SectionCard.vue';
import MessageContent from '@/components/ui/MessageContent.vue';
import NoticeBox from '@/components/ui/NoticeBox.vue';
import SettingsRefusal from '@/components/settings/SettingsRefusal.vue';
import { stripTagPrefix, miloVersionLabel, miloRowAction } from '@/utils/miloRelease';

function getProgramIcon(programKey) {
  const iconMap = {
    'milo': 'milo',
    'go-librespot': 'spotify',
    'multiroom': 'multiroom',
    'shairport-sync': 'airplay',
    'camilladsp': 'equalizer',
    'qobuz-proxy': 'qobuz',
    'navidrome': 'music_library',
    'bluez-alsa': 'bluetooth'
  };
  return iconMap[programKey] || 'settings';
}

function getProgramDisplayName(program, key) {
  const nameOverrides = {
    'go-librespot': t('audioSources.spotify'),
    'multiroom': t('audioSources.multiroom'),
    'shairport-sync': t('audioSources.airplay'),
    'camilladsp': t('equalizer.title'),
    'qobuz-proxy': t('audioSources.qobuz'),
    'navidrome': t('audioSources.musicLibrary'),
    'bluez-alsa': t('audioSources.bluetooth')
  };
  return nameOverrides[key] || program.name;
}

function getVersionLabel(key) {
  const labelOverrides = {
    'multiroom': 'snapcast',
    'shairport-sync': 'shairport-sync',
    'camilladsp': 'camilladsp',
    'qobuz-proxy': 'qobuz-proxy',
    'bluez-alsa': 'bluez-alsa'
  };
  return labelOverrides[key] || key;
}

const { t } = useI18n();
const unifiedStore = useUnifiedAudioStore();
const multiroomStore = useMultiroomStore();
const settingsStore = useSettingsStore();
const updatesStore = useUpdatesStore();

// Update state and `programs/*` WS handling live in updatesStore (handlers
// registered centrally in App.vue); this component only renders store state.
const {
  localPrograms, localProgramsLoading, localProgramsError, startRefusal,
  satellites, satellitesError, satelliteByMacId, miloUpdateFailure, rollbackNotice,
} = storeToRefs(updatesStore);
const {
  loadLocalPrograms, loadSatellites, recheckPrograms,
  canUpdateLocal, startLocalUpdate,
  startSatelliteUpdate, startSatelliteAppUpdate, startSatelliteCamillaUpdate,
  isLocalUpdating, isLocalUpdateCompleted,
  isSatelliteUpdating, isSatelliteUpdateCompleted,
  isSatelliteAppUpdating, isSatelliteAppUpdateCompleted,
  isSatelliteCamillaUpdating, isSatelliteCamillaUpdateCompleted,
  isSatelliteAwaitingReturn, satelliteAppFailure, satelliteUpdateFailure, satelliteCamillaFailure,
  localUpdateFailure, localUpdateTarget, localUpdateVersion,
  isMiloUpdating, isLocalUpdateBusy, isAnySatelliteUpdating, isSatelliteBusy, isSatelliteAppBlocked,
} = updatesStore;

const isMultiroomEnabled = computed(() => unifiedStore.systemState.multiroom_enabled);

const miloVersion = computed(() =>
  miloVersionLabel(localPrograms.value.milo?.installed) || t('updates.notAvailable'));

const miloAction = computed(() => miloRowAction(localPrograms.value.milo));

// The disabled button that states the row when nothing can be pressed.
const MILO_STATUS_LABELS = {
  developmentBuild: 'updates.developmentBuild',
  refusedSignature: 'updates.refusedSignature',
  refusedSchema: 'updates.refusedSchema',
  refusedSystem: 'updates.refusedSystem',
};
const miloStatusLabel = computed(() => t(MILO_STATUS_LABELS[miloAction.value] || 'updates.upToDate'));

// The sentence under a refused row, saying why the channel's release is not offered.
const MILO_REFUSAL_CAUSES = {
  refusedSignature: 'updates.refusedSignatureCause',
  refusedSchema: 'updates.refusedSchemaCause',
  refusedSystem: 'updates.refusedSystemCause',
};
const miloRefusalCause = computed(() => MILO_REFUSAL_CAUSES[miloAction.value] || null);

// A row's Retry after its check failed: the rows stay drawn while it runs, and
// after it when it is refused, the server's detail folded under the sentence.
const rechecking = ref(false);
const recheckRefusal = ref(null);
watch(startRefusal, (detail) => { if (detail !== null) recheckRefusal.value = null; });
async function recheck() {
  if (rechecking.value) return;
  rechecking.value = true;
  recheckRefusal.value = null;
  // One refusal at a time: two sticky boxes at the panel's bottom overlap.
  startRefusal.value = null;
  try {
    await recheckPrograms({ errorRef: recheckRefusal });
  } finally {
    rechecking.value = false;
  }
}

// The offer points both ways. A release GitHub stops publishing — withdrawn
// because it turned out bad — is offered back to every unit that took it, and
// the button has to say so rather than calling a return an update. Which
// direction it is comes from the backend, like every other decision here.
const miloButtonLabel = computed(() => {
  const version = stripTagPrefix(localPrograms.value.milo?.latest?.tag_name);
  const withdrawn = localPrograms.value.milo?.latest?.withdrawn;
  if (isLocalUpdating('milo')) {
    return withdrawn ? t('updates.revertingTo', { version }) : t('updates.updating');
  }
  if (withdrawn) return t('updates.revertTo', { version });
  return miloRetry.value ? t('updates.retry') : t('updates.update');
});

const miloButtonIcon = computed(() => {
  if (localPrograms.value.milo?.latest?.withdrawn) return 'clockCounterClockwise';
  return miloRetry.value ? 'arrowClockwise' : 'downloadSimple';
});

// Non-local satellites: online clients, plus those an update took offline —
// while it runs, and until Snapcast admits them again after it ended — and
// those holding an app push they did not take, for as long as they do. Sorted
// by name alone: `clientList` puts online clients first, which moved the
// section of a satellite to the bottom while its update restarted it.
const anticipatedSatellites = computed(() =>
  multiroomStore.clientList
    .filter(c => {
      if (c.is_local) return false;
      if (c.online) return true;
      return isSatelliteBusy(c.mac_id) || isSatelliteAwaitingReturn(c.mac_id) || !!satelliteAppFailure(c.mac_id);
    })
    .sort((a, b) => (a.name || a.mac_id).localeCompare(b.name || b.mac_id, undefined, { sensitivity: 'base' }))
);

// The inventory is a live probe of each satellite's own API, so a client
// missing from it is one that did not answer. Expected before the first fetch
// and across the restart an update puts it through — anywhere else a skeleton
// would claim to be loading something nobody is fetching.
function isSatelliteLoading(macId) {
  return satellites.value === null
    || isSatelliteAwaitingReturn(macId)
    || isSatelliteUpdating(macId)
    || isSatelliteAppUpdating(macId)
    || isSatelliteCamillaUpdating(macId);
}

// A satellite's verdict, and the outcome of the server's own last update: the
// two trials end the same ways, and `rollback_failed` is the server's alone.
const APP_FAILURE_CAUSES = {
  rolled_back: 'updates.failureRolledBack',
  rollback_failed: 'updates.failureRollbackFailed',
  did_not_return: 'updates.failureDidNotReturn',
  rejected: 'updates.failureRejected'
};

// A retry in flight is the question the failure asked again.
function appFailureShown(macId) {
  return shownFailure(satelliteAppFailure(macId), isSatelliteAppUpdating(macId));
}

// The release on offer is the one that was put back: a press is a retry. With
// another one on offer (the fix, published since), a press is an update, and
// the failure of a release no longer offered is not this row's to show — once
// its banner, which sends the reader here for the details, is closed. A record
// that names no release (a journal the card could not read) is never stale.
const miloFailureOffered = computed(() => !!miloUpdateFailure.value
  && miloUpdateFailure.value.to_version === localPrograms.value.milo?.latest?.tag_name);

const miloFailureShown = computed(() =>
  !!miloUpdateFailure.value && !isLocalUpdating('milo')
  && (miloFailureOffered.value || miloAction.value !== 'update'
    || !!rollbackNotice.value || !miloUpdateFailure.value.to_version));

const miloRetry = computed(() => miloFailureShown.value && miloFailureOffered.value);

const miloFailureCause = computed(() => {
  const key = APP_FAILURE_CAUSES[miloUpdateFailure.value?.outcome];
  return key ? t(key) : null;
});

function appFailureCause(macId) {
  return failureCause(satelliteAppFailure(macId));
}

// A satellite's snapclient and CamillaDSP rows say how their last install
// ended the way its app row does, and a press is then a retry.
function failureCause(failure) {
  const key = APP_FAILURE_CAUSES[failure?.verdict];
  return key ? t(key) : null;
}

function shownFailure(failure, updating) {
  return !!failure && !updating;
}

function programButtonLabel(failure, updating) {
  if (updating) return t('updates.updating');
  return failure ? t('updates.retry') : t('updates.update');
}

function appButtonLabel(macId) {
  return programButtonLabel(satelliteAppFailure(macId), isSatelliteAppUpdating(macId));
}

const programToDockApp = {
  'go-librespot': 'spotify',
  'multiroom': 'multiroom',
  'shairport-sync': 'airplay',
  'qobuz-proxy': 'qobuz',
  'navidrome': 'music_library',
  'bluez-alsa': 'bluetooth'
};

function isProgramEnabled(programKey) {
  const dockKey = programToDockApp[programKey];
  if (!dockKey) return true;
  return settingsStore.dockApps[dockKey] !== false;
}

// +1 for CamillaDSP which is always visible (not dock-gated)
const enabledProgramCount = computed(() =>
  Object.keys(programToDockApp).filter(isProgramEnabled).length + 1
);

// === DISPLAY HELPERS ===

function getLocalInstalledVersion(program) {
  const versions = program.installed?.versions || {};
  const versionValues = Object.values(versions);
  return versionValues.length > 0 ? versionValues[0] : null;
}

// A program this unit does not have yet is not "not available": the unit
// installs it itself once online (backend/core/installs/), go-librespot first.
function installedLabel(program) {
  const version = getLocalInstalledVersion(program);
  if (version) return version;
  return program.installed?.status === 'not_installed'
    ? t('updates.notInstalledYet')
    : t('updates.notAvailable');
}

function getLocalLatestVersion(program) {
  return program.latest?.version || null;
}

// What the running install is, for the one button left while it runs. The
// row still carries its choices — the list is refetched only once it ends — so
// the button keeps saying what it was pressed to do.
function isFromMenu(programKey) {
  const returning = localUpdateTarget(programKey) === 'validated' && !!rows.value[programKey]?.validated;
  return returning || !!localUpdateVersion(programKey);
}

function runningLabel(programKey) {
  const version = localUpdateVersion(programKey);
  if (version) return t('updates.installingVersion', { version });
  if (isFromMenu(programKey)) return t('updates.revertingTo', { version: rows.value[programKey].validated });
  return t('updates.updating');
}

// Milō's row has its own outcome (`miloUpdateFailure`); every other row keeps
// its last failed install until the next one ends.
function localFailureShown(programKey) {
  return programKey !== 'milo' && !!localUpdateFailure(programKey) && !isLocalUpdating(programKey);
}

function retryShown(programKey) {
  const row = rows.value[programKey];
  return localFailureShown(programKey) && canUpdateLocal(programKey)
    && !!(row?.update || row?.choices.length);
}

// The same install again: the release the press named, else — a screen that
// only learned of the update from the server — the one the row offers.
function retryLocal(programKey) {
  const failure = localUpdateFailure(programKey);
  const target = failure?.target || rows.value[programKey]?.update?.target || 'validated';
  startLocalUpdate(programKey, target, target === 'upstream' ? failure?.version : null);
}

function installVersion(programKey, version) {
  if (version === rows.value[programKey]?.validated) {
    startLocalUpdate(programKey, 'validated');
  } else {
    startLocalUpdate(programKey, 'upstream', version);
  }
}

// The decisions a program row can offer, taken once per program.
//
// `update` is the release the brand button installs and the target it asks the
// backend for: what upstream published past the manifest when there is such a
// release, otherwise the manifest's own version. `choices` is the tag menu:
// every release in the backend's `trials` window, plus the manifest's version
// while the unit runs something past it (`latest.validated` exists for that
// case alone) — newest first, minus what runs.
//
// Every one of those is decided by the backend. Nothing here orders or
// compares two versions: doing it on both sides is how the two answers come to
// disagree.
const rows = computed(() => {
  const out = {};
  for (const [key, program] of Object.entries(localPrograms.value)) {
    const upstream = program.latest?.upstream;
    const validated = program.latest?.validated?.version || null;
    let update = null;
    let choices = [];
    if (!isLocalUpdateCompleted(key)) {
      if (program.update_available && !validated) {
        // Behind the manifest: catching up comes before trying something newer,
        // and `upstream.ahead` is measured against the pin rather than against
        // what is installed — so it stays true on a unit that never reached it.
        update = { target: 'validated', version: getLocalLatestVersion(program) };
      } else {
        if (upstream?.ahead) {
          update = { target: 'upstream', version: upstream.version };
        }
        const installed = getLocalInstalledVersion(program);
        const versions = (program.latest?.trials || []).map(release => release.version);
        if (validated) versions.push(validated);
        choices = versions
          .filter(version => version !== installed)
          .map(version => ({
            value: version,
            label: `${getVersionLabel(key)} ${version}`,
            ...(version === validated && { icon: 'sealCheck', iconLabel: t('updates.validated') })
          }));
        // A menu holding only what the brand button installs says nothing new.
        if (choices.length === 1 && choices[0].value === update?.version) choices = [];
      }
    }
    // No "validated" update while a trial is recorded: that target is the
    // return, and it installs the manifest's version — which is not the one
    // this row would print beside it. It lives in the menu instead.
    // Nothing offered because GitHub was not asked is not up to date.
    out[key] = { update, choices, validated, checkFailed: program.check_failed === true };
  }
  return out;
});

// === LIFECYCLE ===

onMounted(async () => {
  startRefusal.value = null;
  // Both inventories resync centrally in App.vue::resyncStores — a reconnect
  // handler here would fetch the satellites a second time.
  const tasks = [loadLocalPrograms()];
  if (isMultiroomEnabled.value) {
    tasks.push(loadSatellites());
  }
  await Promise.all(tasks);
});
</script>

<style scoped>
/* The two groups and the line between them carry their own gap, so a single
   token spells the space above the line and below it. The section's own
   `--space-04` no longer reaches them — it sees one child — and it stays the
   gap *inside* each group, between a title and what it introduces. `--space-06`
   is the one token that stays above that fixed 16 px at both sizes while still
   shrinking on mobile: `--space-05` lands *on* it there, and the card flattens
   to a single rhythm in which the two groups stop reading as two. */
.update-groups {
  display: flex;
  flex-direction: column;
  gap: var(--space-06);
}

.update-group {
  display: flex;
  flex-direction: column;
  gap: var(--space-04);
}

.section-divider {
  height: 1px;
  background: var(--color-border);
}

.programs-list {
  display: flex;
  flex-direction: column;
  gap: var(--space-03);
}

.program-item {
  display: grid;
  /* The actions hug their label; everything left over goes to the version line,
     which is the part that grows — a satellite's reads
     "milo 0.1.0 (c6247d94) > 0.1.0 (2e21c957)". Two equal columns wrapped it
     while half the row sat empty. */
  grid-template-columns: 1fr auto;
  align-items: center;
  gap: var(--space-03);
}

.program-item:first-child {
  padding-top: var(--space-02);
}

.program-item:not(:last-child) {
  border-bottom: 1px solid var(--color-border);
  padding-bottom: var(--space-03);
}

.program-info {
  display: grid;
  grid-template-columns: auto 1fr;
  grid-template-areas:
    "icon name"
    "icon version";
  gap: var(--space-01) var(--space-03);
}

.program-icon {
  grid-area: icon;
}

.program-name {
  grid-area: name;
  color: var(--color-text);
  align-self: end;
}

.program-version {
  grid-area: version;
  color: var(--color-text-secondary);
  align-self: start;
}

.version-new {
  color: var(--color-brand);
}

/* Under the version, in the text column: the icon keeps its two rows. */
.program-failure {
  grid-column: 2;
  display: flex;
  flex-direction: column;
  gap: var(--space-01);
  min-width: 0;
}

.failure-cause {
  color: var(--color-error);
}

/* A traceback line has no spaces to break on. */
.failure-detail {
  color: var(--color-text-secondary);
  overflow-wrap: anywhere;
}

.section-note {
  color: var(--color-text-secondary);
}

.satellite-name {
  color: var(--color-text-secondary);
}

.program-actions {
  display: flex;
  justify-content: flex-end;
  align-items: center;
  gap: var(--space-02);
}

.action-compact {
  display: none;
}

/* IconButton's small plate is 40px against Button's 36px: side by side, the
   icon stood taller than the text button beside it. 24px icon + 6px padding
   matches `btn--small`, and it is IconButton's own small size in the mobile layout. */
.row-icon-button {
  padding: 6px;
  border-radius: var(--radius-03);
}

/* One cell for the skeleton and the list it reveals: they crossfade in place. */
.crossfade-wrapper {
  display: grid;
}

.crossfade-wrapper>* {
  grid-area: 1 / 1;
}

.program-item-skeleton {
  display: grid;
  grid-template-columns: auto 1fr auto;
  grid-template-areas:
    "icon name button"
    "icon version button";
  align-items: center;
  /* Same column gap as .program-info / .program-item, so the icon and the text
     don't shift sideways when the skeleton crossfades into the real row. */
  gap: var(--space-01) var(--space-03);
}

.program-item-skeleton:first-child {
  padding-top: var(--space-02);
}

.program-item-skeleton:not(:last-child) {
  border-bottom: 1px solid var(--color-border);
  padding-bottom: var(--space-03);
}

.skeleton-icon {
  grid-area: icon;
  width: 48px;
  height: 48px;
  /* AppIcon's own radius, not a rounder one of our choosing. */
  border-radius: var(--radius-02);
}

.skeleton-name {
  grid-area: name;
  width: 120px;
  /* Each bar is exactly the line box of the text it stands in, and hugs the
     same edge — .program-name is `end`, .program-version is `start` — so the
     pair sits where the real pair sits once the 48px icon has grown both
     rows. A height in `em` of the font size was ~2px over, twice. */
  height: var(--line-height-h4);
  align-self: end;
  border-radius: var(--radius-02);
}

.skeleton-version {
  grid-area: version;
  width: 180px;
  height: var(--line-height-mono-medium);
  align-self: start;
  border-radius: var(--radius-02);
}

.skeleton-button {
  grid-area: button;
  /* Button `size="small"`: 36px tall, 12px of side padding, --radius-03, and
     `heading-4` for the label — which the block carries, invisibly, because a
     fixed width is a width that is wrong in every locale. The row almost
     always settles on "Up to date", so standing in for that button is what
     makes the block the size of the one that replaces it. */
  height: 36px;
  padding: 0 12px;
  border-radius: var(--radius-03);
  justify-self: end;
  color: transparent;
  user-select: none;
}

/* Responsive */
@media (max-aspect-ratio: 4/3) and (max-width: 1023px) {
  /* The actions stay on the info line, as icons. */
  .program-item {
    column-gap: var(--space-02);
  }

  .program-item:first-child {
    padding-top: 0;
  }

  .program-info {
    gap: var(--space-01) var(--space-02);
  }

  /* AppIcon renders `:size` as an inline style — nothing else outranks it. */
  .program-icon {
    width: 44px !important;
    height: 44px !important;
  }

  .action-wide {
    display: none;
  }

  .action-compact {
    display: flex;
  }

  /* Hide "Up to date" button and skeleton button on mobile */
  .btn-up-to-date,
  .skeleton-button {
    display: none;
  }

  /* Skeleton responsive */
  .program-item-skeleton {
    grid-template-columns: auto 1fr;
    grid-template-areas:
      "icon name"
      "icon version";
    gap: var(--space-01) var(--space-02);
  }

  .program-item-skeleton:first-child {
    padding-top: 0;
  }

  .skeleton-icon {
    width: 44px;
    height: 44px;
  }

  .skeleton-name {
    width: 100px;
  }

  .skeleton-version {
    width: 160px;
  }
}
</style>
