import Foundation
import NowPlaying

/// Ce que montre la carte quand rien n'est nommé — pas de titre, ou une session
/// connectée qui ne nomme pas à la fois son titre, son artiste et sa pochette
/// (`MiloAudioState.shown`) : le nom de la source sur son icône du dock, et qui
/// émet quand quelqu'un émet — la carte de Milō pour une source que la table ne
/// connaît pas, et pour `none` le temps que le `end` de Milō arrive.
///
/// **L'app ne ferme plus jamais la carte.** Elle le faisait dès que
/// `MiloAudioState.shown` était vide, pendant que le push de Milō, lui, gardait
/// une carte — l'icône macOS pour un Mac. D'où un Mac qui avait son icône app
/// fermée et perdait sa carte app ouverte (constaté le 25/09/2026). Désormais
/// tout état se dessine, et seul Milō ferme la carte : aussitôt sur `none`,
/// cinq minutes après la fin de la lecture sinon (`SESSION_IDLE_GRACE_S`) —
/// choix de Leo, le 25/09/2026.
///
/// Hors de `MiloNowPlayingBridge`, qui est `@available(iOS 27, *)` : le macro
/// `@Test` refuse une fonction moins disponible que la cible de test, et la
/// règle ne tient qu'à l'état.
enum MiloSourceCard {

    struct Card: Equatable {
        let title: String
        let artist: String?
        let artwork: String
    }

    /// Les libellés français du dock, figés plutôt que traduits.
    ///
    /// **La même table que `SOURCE_CARDS` dans `backend/core/push/payloads.py`,
    /// à changer des deux côtés ou pas du tout.** Le push de Milō et cette app
    /// construisent la même carte ; deux orthographes feraient basculer
    /// l'écran verrouillé de l'une à l'autre à chaque aller-retour. Milō ne
    /// connaît pas la langue du téléphone, d'où des noms fixes.
    ///
    /// Les icônes sont des fichiers statiques de Milō
    /// (`frontend/public/now-playing/`), rendus à 600 px à bords perdus :
    /// iOS arrondit lui-même.
    static let sources: [String: (title: String, icon: String)] = [
        "spotify": ("Spotify", "spotify"),
        "qobuz": ("Qobuz", "qobuz"),
        "tidal": ("TIDAL", "tidal"),
        "airplay": ("AirPlay", "airplay"),
        "bluetooth": ("Bluetooth", "bluetooth"),
        "mac": ("Récepteur macOS", "macos"),
        "radio": ("Webradio", "radio"),
        "podcast": ("Podcasts", "podcast"),
        "music_library": ("Bibliothèque", "music-library"),
        "cd": ("Lecteur CD", "cd"),
    ]

    /// `none`, et une source que la table ne connaît pas encore.
    static let milo = (title: "Milō", icon: "milo")

    /// Ce que la carte nomme : la session, sinon la reprise
    /// (`MiloAudioState.shown`), une piste de CD sans titre sous son numéro,
    /// dans la langue du téléphone (`MiloUntitledTrack`). Une session
    /// `connected` n'y nomme sa piste qu'avec un titre, un artiste et une
    /// pochette, sinon c'est la carte de sa source — la règle de l'écran de
    /// Milō (D14) et de son push. Le seuil de 300 px qu'applique l'écran de
    /// Milō à la pochette d'un émetteur AirPlay reste propre à cet écran.
    static func shown(for state: MiloAudioState) -> MiloAudioState.Shown? {
        state.shown(untitledTrack: { MiloUntitledTrack.title($0) })
    }

    /// Ce que les attributs portent de la piste montrée.
    struct Named: Equatable {
        let id: String
        let title: String?
        let trackNumber: Int?
    }

    /// Le titre de la piste montrée ou, pour une piste de CD que rien ne
    /// nomme, son numéro sans titre : l'extension le nomme dans la langue du
    /// téléphone. C'est ce que pousse Milō (`payloads.shown_track` dans
    /// `backend/core/push/payloads.py`), identifiant compris — deux formes de
    /// la même carte la feraient basculer à chaque aller-retour.
    static func named(_ shown: MiloAudioState.Shown, in state: MiloAudioState) -> Named {
        let record = shown.isSession ? state.session?.title : state.resume?.title
        if case .cd(let number?) = state.details, (record ?? "").isEmpty {
            return Named(id: MiloTrackID.make(source: state.source, trackNumber: number),
                         title: nil, trackNumber: number)
        }
        return Named(id: MiloTrackID.make(source: state.source, title: shown.title),
                     title: shown.title, trackNumber: nil)
    }

    /// Les commandes qui rendent ce qu'une carte au repos montre — la seule
    /// chose qu'elle puisse encore offrir.
    static let resumeCommands: Set<String> = ["resume", "resume_playback"]

    /// Les commandes que l'écran verrouillé peut offrir pour cet état.
    ///
    /// Avec une session, ce que la source accepte maintenant. Sans session,
    /// seulement reprendre ce que la carte nomme : la radio garde `next`/`prev`
    /// à l'arrêt pour parcourir ses favorites, mais une carte où rien ne joue
    /// n'offre rien d'autre (demande de Leo, 25/09/2026). La même règle que
    /// `lock_screen_controls` côté Milō.
    static func lockScreenControls(for state: MiloAudioState) -> [String] {
        guard state.session == nil else { return state.controls }
        return state.controls.filter(resumeCommands.contains)
    }

    static func card(for state: MiloAudioState) -> Card {
        let entry = sources[state.source] ?? milo
        let senders = state.session?.senders ?? []
        return Card(
            title: entry.title,
            artist: senders.isEmpty ? nil : senders.joined(separator: ", "),
            artwork: "/now-playing/\(entry.icon).jpg"
        )
    }
}

/// Les enceintes de `/api/volume/state`, telles que l'app les pousse à la
/// carte : celles que Milō moyenne, à leur niveau normalisé 0…1.
///
/// **Une lecture ratée n'est pas une liste vide.** `nil` veut dire « on ne
/// sait pas », `[]` « Milō n'a aucune enceinte à régler » ; seule la seconde
/// se pousse. Le 25/11/2026 à 14:42:56.000, l'iPhone se verrouillait pendant
/// une passe de l'app : `stopPump` a annulé la requête de volume (-999),
/// `buildDevices` en a fait `[]`, et l'app a poussé `devices: []` à la session
/// 3 ms plus tard. L'extension n'avait plus rien à rendre, la barre de
/// l'écran verrouillé est restée vide et inerte jusqu'au push de Milō suivant,
/// celui d'un changement de volume, deux minutes après.
///
/// Hors de `MiloNowPlayingBridge`, comme `MiloSourceCard`, pour être testé.
enum MiloVolumeSpeakers {

    struct Speaker: Equatable {
        let id: String
        let volume: Double
    }

    /// `nil` quand la réponse ne se lit pas ; sinon les enceintes disponibles
    /// et réglables, triées par identifiant — le même filtre que `_devices`
    /// côté Milō.
    static func parse(_ data: Data) -> [Speaker]? {
        guard let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let payload = json["data"] as? [String: Any],
              let clients = payload["clients"] as? [String: [String: Any]]
        else { return nil }

        return clients.keys.sorted().compactMap { mac -> Speaker? in
            let client = clients[mac]
            guard client?["available"] as? Bool ?? true else { return nil }
            guard client?["volume_control"] as? Bool ?? true else { return nil }
            return Speaker(id: mac, volume: client?["volume"] as? Double ?? 0)
        }
    }
}

/// Ouvre et entretient la session Now Playing pendant que l'app tourne.
///
/// C'est le chemin **sans APNs** : `RemoteMediaSession.update(_:)` est un appel
/// local, et tant que l'app est au premier plan il n'y a aucune raison de passer
/// par Apple pour un état qu'on peut lire directement sur le LAN.
///
/// Le push reste indispensable pour la suite — quand l'app est tuée, seule
/// l'extension réveillée par APNs peut entretenir la session. Mais les deux
/// chemins aboutissent au même endroit : le système demande à l'extension de
/// construire la session, ici comme là.
@available(iOS 27, *)
@MainActor
enum MiloNowPlayingBridge {

    private static var session: RemoteMediaSession<MiloSessionAttributes>?

    /// Trace du dernier essai, lisible depuis le Mac via le conteneur de l'app.
    /// Sans elle, un `start` refusé est indiscernable d'un `start` jamais tenté.
    private static let statusKey = "milo_nowplaying_status"

    private static var pump: Task<Void, Never>?

    /// Les sessions dont on a constaté qu'elles refusent leurs `update`.
    ///
    /// Un ensemble, et pas un seul identifiant : `sessions()` peut en énumérer
    /// plusieurs mortes à la fois, et n'en écarter qu'une ferait reprendre la
    /// suivante au tour d'après. Vidé dès qu'un `update` aboutit — un
    /// identifiant écarté pour toujours interdirait de reprendre une session
    /// que le système aurait légitimement rouverte sous le même nom.
    private static var disowned: Set<String> = []

    /// Ce qui, dans les attributs, change réellement ce qui est affiché.
    private static var lastSignature = ""

    /// Dernière position connue, l'instant qu'elle décrivait, et si ça jouait.
    /// Sert uniquement à `positionJumped(_:)`.
    private static var lastElapsed: TimeInterval?
    private static var lastCapturedAt = Date.distantPast
    private static var lastWasPlaying = false

    /// Au-delà de trois secondes, l'écart ne s'explique plus par le temps qui
    /// passe ni par la gigue du réseau.
    private static let seekTolerance: TimeInterval = 3

    /// La position a-t-elle bougé autrement qu'en avançant toute seule ?
    ///
    /// La position est exclue de `displaySignature`, et c'est justifié : elle
    /// change en permanence, et l'annoncer à chaque passe ferait reconstruire la
    /// session toutes les deux secondes pour ne rien dire de neuf.
    ///
    /// Mais un `seek` fait **ailleurs** — depuis l'app, l'écran de Milō, un
    /// autre client — la déplace d'un coup sans toucher à aucun autre champ.
    /// Rien ne l'annonçait, et la tête de lecture continuait d'interpoler depuis
    /// un horodatage périmé jusqu'au changement de piste. On compare donc la
    /// position reçue à celle qu'on extrapolait.
    ///
    /// **Met à jour son propre état de suivi** : à appeler exactement une fois
    /// par passe, et avant toute sortie anticipée.
    private static func positionJumped(_ a: MiloSessionAttributes) -> Bool {
        defer {
            lastElapsed = a.elapsedTime
            lastCapturedAt = a.capturedAt
            lastWasPlaying = a.isPlaying
        }
        guard let previous = lastElapsed else { return false }

        // Un flux n'a pas de tête de lecture : `duration` y vaut 0 et
        // `elapsedTime` reste à zéro pour toujours. L'extrapolation, elle,
        // continue d'avancer — si bien que toute passe un peu espacée
        // (arrière-plan, réseau lent) serait lue comme un saut et
        // reconstruirait la session pour rien, exactement ce que la signature
        // est là pour éviter. Rien à comparer, donc rien à annoncer.
        guard (a.currentTrack?.duration ?? 0) > 0 else { return false }

        // À l'arrêt, rien ne doit avoir avancé. Une bascule lecture/pause change
        // déjà la signature, donc elle pousse de toute façon.
        let advance = lastWasPlaying ? a.capturedAt.timeIntervalSince(lastCapturedAt) : 0
        return abs(a.elapsedTime - (previous + advance)) > seekTolerance
    }

    private static func displaySignature(_ a: MiloSessionAttributes) -> String {
        let track = a.currentTrack
        // Les enceintes, pas leurs niveaux. Un changement de volume arrive à la
        // carte par le push de Milō, 0,2 à 0,35 s après (mesuré le 27/09/2026,
        // téléphone verrouillé) ; cette boucle, qui relit Milō toutes les deux
        // secondes, le republiait 0 à 2 s plus tard : 43 `update reçu` pour
        // 28 pushes, app ouverte, contre 11 pour 11 app suspendue. Au mieux un
        // doublon, au pire un niveau relu juste avant le changement, qui aurait
        // ramené la barre en arrière.
        let speakers = a.devices.map(\.id).joined(separator: ",")
        return [
            a.isPlaying ? "1" : "0",
            track?.id ?? "-",
            track?.title ?? "-",
            track?.artist ?? "-",
            track?.album ?? "-",
            track?.artworkURL ?? "-",
            String(Int((track?.duration ?? 0).rounded())),
            speakers,
            // Les boutons de l'écran verrouillé : ils changent seuls quand une
            // session finit sur la piste qu'elle reprendrait — même titre, même
            // pochette, mais −15 / +30 à éteindre.
            (a.controls ?? []).joined(separator: ",")
        ].joined(separator: "|")
    }

    /// Entretient la session tant que l'app est au premier plan.
    ///
    /// Sans ça, la session gardait ce qui était vrai au lancement : on voyait
    /// encore la piste Spotify d'avant pendant que la bibliothèque musicale
    /// jouait.
    ///
    /// Cette boucle ne tient que pendant que l'app est ouverte, et elle s'arrête
    /// dès qu'elle ne l'est plus — interroger Milō toutes les deux secondes
    /// depuis l'arrière-plan ne servirait qu'à vider la batterie. Le relais,
    /// c'est le push : Milō pousse ses `update` à la session, et c'est ce qui
    /// tient l'écran verrouillé. Tant que ce relais était muet, l'arrêt de cette
    /// boucle *était* le gel de l'affichage — voir `reconcileSession`, qui est
    /// la moitié de ce qui l'empêchait de fonctionner.
    ///
    /// `startPump` part de **deux** endroits — `didFinishLaunching` et
    /// `sceneDidBecomeActive` — et les deux se suivent de près au démarrage à
    /// froid. Annuler la boucle précédente ne suffit pas : l'annulation n'arrête
    /// pas un `refresh()` déjà engagé au-delà de ses `await`, si bien que deux
    /// passes pouvaient se chevaucher, et se disputer la session qu'elles
    /// tiennent.
    ///
    /// La nouvelle boucle attend donc que l'ancienne ait vraiment rendu la main
    /// avant de commencer. `refresh()` n'est jamais réentrant.
    static func startPump() {
        let previous = pump
        // Annulée ici, de façon synchrone, et pas depuis la nouvelle tâche : un
        // `stopPump()` immédiat annulerait celle-ci avant qu'elle n'exécute sa
        // première ligne, et l'ancienne boucle tournerait alors pour toujours.
        previous?.cancel()

        pump = Task {
            await previous?.value

            // Les échecs d'avant l'arrière-plan ne disent rien du réseau
            // d'après : les compter ferait fermer la carte au premier raté du
            // retour, pendant que le Wi-Fi se réassocie. Remis à zéro ici,
            // après l'ancienne boucle, et pas avant : la passe qu'on vient
            // d'annuler pouvait encore compter un échec derrière la remise à
            // zéro, et la nouvelle boucle partait alors à un.
            unreachablePasses = 0

            // Les sessions écartées aussi. `disowned` ne se vide que sur un
            // `update` réussi — et une session écartée n'en reçoit plus aucun.
            // Quand c'est la seule que le système tient, rien ne la reprenait
            // donc jamais : ni `update`, ni demande d'écran, et `systemHoldsAny`
            // interdisait d'en ouvrir une autre. La carte restait invisible app
            // ouverte jusqu'à sa fin. Un refus d'il y a une mise en arrière-plan
            // ne prouve plus rien ; si la session est vraiment morte, le premier
            // `update` la refusera de nouveau, une fois par retour au premier
            // plan.
            disowned.removeAll()

            while !Task.isCancelled {
                await refresh()
                await waitForNextPass()
            }
        }

        // À côté de la boucle, pas dedans : c'est un dépôt d'avance pour
        // l'extension, dont rien n'attend le résultat. Il se borne lui-même à un
        // passage toutes les dix minutes.
        Task { await MiloAPIClient.primeFavoriteStationArtwork() }
    }

    /// Deux secondes entre deux passes — sauf quand Milō joue et que le
    /// système ne tient aucune carte : le rapport de la passe vient de faire
    /// partir le `start` de Milō, et on guette la session qu'il ouvre pour la
    /// réclamer dès qu'elle paraît.
    ///
    /// `requestToBecomeSystemPrimary()` exige le premier plan, et une session
    /// née d'un push ne peut pas réclamer l'écran elle-même. Le `start` met
    /// une seconde environ à devenir une session ici ; attendue au rythme de
    /// deux secondes, la carte n'était réclamée que deux à trois secondes
    /// après l'ouverture de l'app, et un aller-retour plus court la laissait
    /// hors de l'écran verrouillé (25/11/2026).
    private static func waitForNextPass() async {
        guard !systemHoldsAny, playingSince != nil else {
            try? await Task.sleep(for: .seconds(2))
            return
        }
        for _ in 0..<Int(2 / startWatchInterval) {
            try? await Task.sleep(for: .seconds(startWatchInterval))
            if Task.isCancelled { return }
            let held = (try? await RemoteMediaSession<MiloSessionAttributes>.sessions()) ?? []
            if !held.isEmpty { return }
        }
    }

    /// Un quart de seconde : à côté de la seconde du `start`, et quatre
    /// énumérations par seconde ne durent que le temps qu'il arrive.
    private static let startWatchInterval: TimeInterval = 0.25

    static func stopPump() {
        pump?.cancel()
        // `pump` n'est **pas** remis à nil : c'est la référence dont le prochain
        // `startPump` a besoin pour attendre que cette boucle-ci ait vraiment
        // rendu la main. L'oublier ici rouvrait la fenêtre de chevauchement à
        // chaque aller-retour arrière-plan → premier plan, qui est de loin le
        // chemin le plus fréquent — bien plus que le double départ au lancement.
        // Une tâche terminée ne coûte que sa référence.
    }

    static func refresh() async {
        // Ce que l'extension n'a pas pu enregistrer elle-même — voir
        // `MiloAPIClient.pendingSessionTokenKey`. Sans token, Milō ne peut pas
        // pousser ses `update` à la session, la déclare inadressable, et en
        // ouvre une rivale que le système n'affiche pas.
        await MiloAPIClient.drainPendingSessionToken()
        MiloPushToStart.retryIfNeeded()

        // Ne rien changer si Milō est injoignable : une coupure réseau n'est
        // pas une fin de lecture, et effacer la carte à chaque paquet perdu la
        // ferait clignoter.
        let audioData: Data
        do {
            audioData = try await MiloAPIClient.get(path: "/api/audio/state")
        } catch {
            // Une passe annulée n'a rien appris du réseau : `startPump` et
            // `stopPump` annulent la boucle en pleine requête, et la requête
            // échoue alors en `URLError.cancelled`. Comptée comme une absence de
            // Milō, elle mettait la carte à un seul raté de sa fermeture.
            if Task.isCancelled || error is CancellationError
                || (error as? URLError)?.code == .cancelled {
                return
            }
            unreachablePasses += 1
            note("pas d'état exploitable depuis Milō")
            await endIfUnreachable()
            return
        }
        unreachablePasses = 0
        MiloAPIClient.lastKnownReachable = true

        // Un état que cette version ne sait pas lire — une valeur inconnue de
        // `service` ou de `phase`, un champ manquant — ne change rien non plus :
        // c'est un désaccord de contrat avec Milō, pas une fin de lecture. Tracé
        // à part, parce que « injoignable » ne se corrige pas pareil.
        let state: MiloAudioState
        do {
            state = try MiloAudioState.decode(audioData)
        } catch {
            note("état illisible : \(error)")
            return
        }

        // Il n'y a plus de « rien à montrer » : un état sans titre se dessine en
        // carte de source (`MiloSourceCard`), et seul Milō ferme la carte —
        // aussitôt sur `none`, au bout de sa grâce sinon.

        // Réconcilier à **chaque** passe, et ici plutôt qu'après la
        // construction.
        //
        // L'app se contentait d'adopter quand elle ne tenait rien, puis gardait
        // sa prise pour toujours. Milō, lui, termine et rouvre des sessions
        // selon ce qui joue : l'app restait alors accrochée à une session morte
        // de son côté pendant que la vivante, invisible, recevait tout.
        await reconcileSession()

        // **Décider avant de payer.** Construire les attributs coûte une
        // requête de plus — `/api/volume/state`, dans `buildDevices` — plus le
        // dépôt de la pochette. Tout état se dessine désormais, y compris quand
        // personne ne tient de session et n'en ouvrira, et ces requêtes toutes
        // les deux secondes partiraient alors à la poubelle — pour toute la
        // durée où l'app reste au premier plan.
        let isPlaying = state.session?.phase == .playing
        notePlayback(isPlaying)
        guard session != nil || mayOpenSession(isPlaying: isPlaying) else {
            note("aucune session, et rien à ouvrir")
            return
        }

        // Sans le volume, rien ne part : des attributs sans enceintes vident la
        // barre de la carte jusqu'au push de Milō suivant. Voir
        // `MiloVolumeSpeakers`. La passe d'après, ou le push de Milō, dira tout.
        guard let attributes = await buildAttributes(from: state) else {
            note("volume illisible, rien poussé")
            return
        }

        // `positionJumped` met à jour son propre suivi, et n'est donc appelé
        // que sur les passes qui construisent vraiment des attributs. Les
        // sorties au-dessus n'en produisent aucun : il n'y a rien à comparer.
        let jumped = positionJumped(attributes)
        let signature = displaySignature(attributes)

        // Personne n'a ouvert ? On ouvre, si quelque chose joue.
        if session == nil {
            await openSession(attributes)
        }

        // Sans session à ce stade, `openSession` vient d'essayer : la garde du
        // début de passe ne laisse construire que si l'ouverture est permise.
        // Il a tracé pourquoi il n'a rien ouvert — refus, session née
        // entre-temps, sessions illisibles — et c'est précisément ce que la
        // trace doit garder. La recouvrir ici rendait un `start` refusé
        // indiscernable d'un `start` jamais tenté.
        guard let session else { return }

        // Ne pousser que ce qui change l'affichage.
        //
        // Pousser toutes les deux secondes faisait reconstruire la session à
        // chaque fois — mesuré, quatre fois en deux secondes — et chaque
        // reconstruction jette l'objet `Artwork` en cours avec son
        // téléchargement : la pochette n'avait jamais le temps d'arriver.
        //
        // La position n'entre pas dans la signature, délibérément : elle change
        // en permanence, et `MediaPlaybackSnapshot` porte déjà un horodatage à
        // partir duquel le système interpole. L'annoncer à chaque seconde ne
        // dirait rien de plus et coûterait tout.
        if signature == lastSignature, !jumped { return }

        // Une passe annulée — l'app quitte le premier plan — ne pousse rien :
        // ses requêtes ont pu échouer en route, et la carte reste à Milō.
        if Task.isCancelled { return }

        do {
            // L'identifiant est celui de la session, jamais le nôtre :
            // `update(_:)` refuse des attributs qui n'en portent pas le sien.
            try await session.update(attributes.with(id: session.id))
            lastSignature = signature
            disowned.removeAll()
            note("update ok (\(session.id))")
        } catch {
            // Une session que Milō ou le système a close continue de refuser
            // chaque `update`. On la lâche, et son identifiant est retenu :
            // `sessions()` peut continuer de l'énumérer, et la réconciliation
            // la reprendrait au tour suivant — on refuserait alors en boucle.
            Self.session = nil
            disowned.insert(session.id)
            lastSignature = ""
            note("update refusé, session lâchée : \(error)")
        }
    }

    /// Passes consécutives sans réponse de Milō.
    private static var unreachablePasses = 0

    /// Deux passes, soit cinq à dix secondes : une requête perdue n'est pas
    /// une sortie de la maison, et fermer la carte pour si peu la perdrait.
    private static let unreachableAfterPasses = 2

    /// Ferme la carte quand Milō ne répond plus — hors de la maison,
    /// typiquement.
    ///
    /// La seule exception à « Milō décide de la fin » : hors du LAN, il ne
    /// peut pas savoir que le téléphone est parti, et ses pushes continuent
    /// d'arriver par APNs. L'extension ne peut pas fermer elle-même —
    /// `RemoteMediaSession.end()` y est indisponible — et se contente de ne
    /// plus rien rendre (`MiloRemoteSession.miloReachable`). L'app, si.
    ///
    /// Au retour, la réconciliation dit à Milō que la session n'existe plus,
    /// et `openSession` en rouvre une si quelque chose joue.
    private static func endIfUnreachable() async {
        guard unreachablePasses >= unreachableAfterPasses else { return }
        MiloAPIClient.lastKnownReachable = false

        guard let session else { return }
        do {
            try await session.end()
            note("Milō injoignable, carte fermée (\(session.id))")
        } catch {
            note("Milō injoignable, fermeture refusée : \(error)")
        }
        // Lâchée dans les deux cas : un `update` sur une session close
        // échouerait de toute façon, et la réconciliation reprendra ce que le
        // système tient encore.
        self.session = nil
        lastSignature = ""
    }

    /// Le système tient-il **une** session, même lâchée par l'app ?
    ///
    /// Distinct de `session != nil` : une session écartée dans `disowned` reste
    /// vivante côté système. Ouvrir alors en créerait une seconde — exactement
    /// la panne du 19/09.
    private static var systemHoldsAny = false

    /// Dernière tentative d'ouverture. Sans ce frein, un refus relancerait une
    /// ouverture toutes les deux secondes.
    private static var lastStartAttempt = Date.distantPast
    private static let startRetryDelay: TimeInterval = 10

    /// Les trois gardes d'`openSession`, lisibles avant d'avoir construit
    /// quoi que ce soit.
    ///
    /// Extraites pour que `refresh()` puisse poser la question avec la seule
    /// `phase` de `/api/audio/state`, sans payer la requête de `buildDevices`
    /// ni la pochette. Une seule définition : deux réponses divergentes à
    /// « va-t-on ouvrir ? » feraient soit construire pour rien, soit renoncer à
    /// une ouverture légitime.
    private static func mayOpenSession(isPlaying: Bool) -> Bool {
        guard !systemHoldsAny, isPlaying,
              Date().timeIntervalSince(lastStartAttempt) > startRetryDelay,
              let playingSince
        else { return false }
        return Date().timeIntervalSince(playingSince) >= miloStartWait
    }

    /// Depuis quand la lecture est vue en cours, passe après passe ; `nil`
    /// sinon.
    private static var playingSince: Date?

    /// La dernière passe qui a lu l'état, et l'écart au-delà duquel ce qu'elle
    /// a vu ne dit plus rien : arrière-plan, app suspendue, Milō injoignable.
    private static var lastPlaybackReadAt = Date.distantPast
    private static let playbackReadGap: TimeInterval = 5

    /// Ce que le `start` de Milō met à devenir une session ici : sa fenêtre
    /// d'une seconde, APNs, puis la construction par l'extension. Mesuré le
    /// 30/10/2026 : deux secondes de lecture à l'écran (11:34:09,6 → 11:34:11,2
    /// pour l'envoi).
    ///
    /// Au-delà, ouvrir reste nécessaire : un `start` perdu, ou un téléphone
    /// sans jeton push-to-start chez Milō, laisserait sinon la musique sans
    /// carte.
    private static let miloStartWait: TimeInterval = 6

    private static func notePlayback(_ isPlaying: Bool) {
        let now = Date()
        if now.timeIntervalSince(lastPlaybackReadAt) > playbackReadGap { playingSince = nil }
        lastPlaybackReadAt = now
        if !isPlaying {
            playingSince = nil
        } else if playingSince == nil {
            playingSince = now
        }
    }

    /// Ouvre une session quand personne ne l'a fait et que la lecture est en cours.
    ///
    /// **C'est le retour d'un chemin retiré le 19/09/2026, et ce n'est pas un
    /// oubli de l'avoir retiré.** Ce qui avait cassé n'était pas l'ouverture :
    /// c'était d'ouvrir *pendant* que Milō en ouvrait une autre par push. Deux
    /// sessions vivantes, la visible déjà morte côté Milō, l'autre recevant tout
    /// sans être vue.
    ///
    /// Trois gardes, et la première est celle qui manquait alors :
    ///
    /// - **le système ne tient rien** — `sessions()` vide, pas seulement « l'app
    ///   n'en tient pas » ; c'est la distinction qui a coûté la panne. Relu
    ///   juste avant le `start`, et pas seulement en début de passe ;
    /// - **quelque chose joue** — et depuis qu'une source arrêtée garde sa
    ///   carte, cette garde-là mérite sa propre justification, plus bas ;
    /// - **un essai toutes les dix secondes** au plus.
    ///
    /// Et l'app peut ce que le push ne peut pas : `requestToBecomeSystemPrimary()`
    /// exige le premier plan. Une session née d'un push naît pendant que l'app
    /// dort, donc elle ne peut jamais réclamer l'écran elle-même. Celle-ci, si.
    ///
    /// Ça ne remplace pas le `start` de Milō, qui reste le seul chemin quand
    /// l'app n'a jamais été lancée. Ça couvre le cas où la musique jouait déjà
    /// avant qu'on ouvre l'app — où rien n'ouvrait de session, puisque Milō
    /// n'envoie un `start` que sur un événement de lecture.
    ///
    /// **Jamais tout de suite : six secondes de lecture vue d'abord**
    /// (`miloStartWait`), la garde « le système ne tient rien » ne voyant pas
    /// un `start` encore en route. Le 30/10/2026, radio lancée depuis l'app :
    /// `24ABE459` ouverte ici, `b37c8445` par Milō 0,3 s après ; Milō a gardé
    /// la sienne, pour laquelle iOS n'a jamais donné de jeton, et aucun
    /// `update` n'est plus parti — un volume monté sur Milo-Mac n'a jamais
    /// atteint la carte.
    ///
    /// Même quand la musique jouait déjà au retour : la passe qui le constate
    /// signale d'abord à Milō que le téléphone ne tient rien
    /// (`reconcileSession`), et Milō répond à ce compte rendu par un `start`
    /// (`align_session_to_playback`). Un raccourci « ça jouait déjà, aucun
    /// `start` ne viendra » refaisait donc les deux sessions. Le prix : six
    /// secondes de plus avant la carte, quand Milō n'en ouvre aucune.
    ///
    /// Le compte repart de zéro dès que les relevés s'interrompent plus de
    /// cinq secondes (`playbackReadGap`) — arrière-plan, suspension, passes
    /// en échec. Un simple passage inactif (Centre de contrôle, Face ID) ne
    /// l'interrompt pas : la boucle continue de tourner.
    ///
    /// **`isPlaying` reste, et ce n'est pas un oubli depuis que tout état se
    /// dessine (`MiloSourceCard`).** Tout dessiner n'est pas tout ouvrir : Milō
    /// n'ouvre une carte que sur une lecture — l'ouvrir au simple choix d'une
    /// source a été essayé le 25/09/2026 et retiré, rien n'y était actionnable
    /// — puis la ferme : aussitôt sur `none`, cinq minutes après la fin de la
    /// lecture sinon, sans que choisir une autre source relance ce délai. Au
    /// repos, Milō ne fait au plus que ré-annoncer la carte qu'il tient déjà,
    /// quand son jeton n'est pas encore arrivé ; il n'en ouvre pas de nouvelle.
    ///
    /// Laisser passer une source arrêtée ici ferait rouvrir, deux secondes
    /// plus tard, la carte que Milō vient de fermer — et pour toujours, la
    /// boucle de premier plan n'ayant aucune expiration à elle. Ce serait
    /// reprendre à Milō le cycle de vie que tout ce fichier lui laisse.
    ///
    /// La carte en pause s'ouvre donc comme avant : pendant que ça jouait. Sa
    /// fin reste l'affaire de Milō.
    private static func openSession(_ attributes: MiloSessionAttributes) async {
        guard mayOpenSession(isPlaying: attributes.isPlaying) else { return }

        // `systemHoldsAny` date de `reconcileSession`, d'avant les requêtes de
        // `buildAttributes` — pochette, volume. Un `start` de Milō
        // arrivé pendant ce temps a déjà ouvert sa session : ouvrir la nôtre
        // referait les deux sessions du 19/09. La passe suivante l'adoptera.
        // Une énumération qui échoue ne dit pas « aucune session » : elle ne
        // dit rien, et ouvrir sur ce silence pouvait refaire les deux sessions.
        let current: [RemoteMediaSession<MiloSessionAttributes>]
        do {
            current = try await RemoteMediaSession<MiloSessionAttributes>.sessions()
        } catch {
            // Compté comme un essai : sans quoi chaque passe repayait la
            // construction des attributs pour abandonner au même endroit.
            lastStartAttempt = Date()
            note("ouverture abandonnée : sessions illisibles (\(error))")
            return
        }
        guard current.isEmpty else {
            systemHoldsAny = true
            note("ouverture abandonnée : une session est née entre-temps")
            return
        }
        lastStartAttempt = Date()

        do {
            // L'identifiant est minté ici : c'est une session à nous, et Milō
            // apprendra son token par l'extension, qui l'enregistre à la
            // construction comme pour n'importe quelle autre.
            let opened = try await RemoteMediaSession.start(
                attributes: attributes.with(id: UUID().uuidString))
            session = opened
            systemHoldsAny = true
            // La signature décrit ce qu'on a poussé ailleurs ; sur une session
            // neuve elle ne vaut rien.
            lastSignature = ""

            // Réclamer l'écran maintenant, tant qu'on est au premier plan.
            try? await opened.requestToBecomeSystemPrimary()
            await MiloAPIClient.reportLiveSessions([opened.id])
            note("session ouverte par l'app (\(opened.id))")
        } catch {
            note("ouverture refusée : \(error)")
        }
    }

    /// Aligne ce qu'on tient sur ce que le système tient, et réclame l'écran.
    ///
    /// **Ici, l'app n'ouvre pas de session : elle adopte.** Ouvrir pendant que
    /// Milō ouvrait aussi, c'était la rivalité qu'on croyait supprimer : mesuré
    /// le 19/09/2026 à 17:46:30, deux sessions vivantes en même temps —
    /// `9AA6ACC5`, ouverte ici, principale et donc
    /// seule visible, mais que Milō avait déjà terminée de son côté ; et
    /// `7e148d0e`, ouverte par le push de Milō, qui recevait tous les `update`
    /// sans que personne ne les voie. Une session ouverte par push ne peut pas
    /// réclamer l'écran elle-même — `requestToBecomeSystemPrimary()` exige le
    /// premier plan, et quand elle naît l'app dort. La seule qui pouvait le
    /// faire était donc celle qu'il ne fallait pas. L'ouverture est revenue
    /// depuis, gardée contre ce cas précis : voir `openSession`.
    ///
    /// Milō est propriétaire du cycle de vie ; l'app ne fait que suivre, et
    /// pousse ses `update` sur le LAN tant qu'elle est ouverte parce que c'est
    /// plus rapide qu'un aller-retour par Apple. Quand rien n'est ouvert, c'est
    /// à Milō d'ouvrir : il pousse un `start` dès que la lecture reprend.
    /// `openSession` ne couvre que la lecture déjà en cours avant qu'on ouvre
    /// l'app.
    ///
    /// Elle ne ferme pas non plus : la carte finit quand Milō l'arrête (voir
    /// `MiloSourceCard`).
    ///
    private static func reconcileSession() async {
        // Un échec n'est pas une liste vide. Lu comme tel, il disait à Milō
        // que le téléphone ne tenait plus rien : Milō retirait le token de la
        // session affichée, et l'app ou un `start` en ouvrait une rivale. On
        // ne touche donc à rien pour cette passe, et on interdit l'ouverture.
        let all: [RemoteMediaSession<MiloSessionAttributes>]
        do {
            all = try await RemoteMediaSession<MiloSessionAttributes>.sessions()
        } catch {
            systemHoldsAny = true
            note("sessions illisibles : \(error)")
            return
        }
        systemHoldsAny = !all.isEmpty

        // Dit à Milō ce que le téléphone tient réellement, **avant** de filtrer.
        //
        // Une session que l'app a lâchée reste vivante côté système ; ce qu'on
        // rapporte ici est l'état de l'appareil, pas la prise de l'app. Filtrer
        // d'abord ferait retirer chez Milō une session bien présente, et la
        // rouvrirait pour rien.
        //
        // C'est la moitié manquante du problème des sessions fantômes : sans ce
        // rapport, un token de session survit à sa session et Milō pousse dans
        // le vide pour toujours. Voir `MiloAPIClient.reportLiveSessions`.
        await MiloAPIClient.reportLiveSessions(all.map(\.id))

        let existing = all.filter { !disowned.contains($0.id) }

        guard let live = existing.first(where: { $0.isSystemPrimary }) ?? existing.first else {
            if session != nil { note("session disparue") }
            session = nil
            return
        }

        if live.id != session?.id {
            session = live
            // La signature décrit ce qu'on a poussé à la session d'avant ; sur
            // une autre elle ne vaut rien, et la garder sauterait la première
            // mise à jour de la nouvelle.
            lastSignature = ""
            note("session adoptée (\(live.id))")
        }

        // Réclamé tant que ce n'est pas obtenu. Une seule demande ne suffit
        // pas : `startPump()` part aussi de `didFinishLaunching`, où la scène
        // n'est pas encore active et où la demande est ignorée sans erreur —
        // c'est ce qui obligeait à lancer l'app **deux** fois pour voir la
        // carte apparaître.
        if !live.isSystemPrimary {
            try? await live.requestToBecomeSystemPrimary()
        }
    }

    // MARK: - Construction

    /// Les attributs complets, à partir de l'état déjà lu.
    ///
    /// Ne décide pas s'il faut une carte — `refresh()` l'a tranché avant
    /// d'appeler, et c'est tout l'intérêt : cette fonction coûte
    /// une requête et un dépôt de pochette, et on ne les paie que pour une
    /// session que quelqu'un lira.
    ///
    /// Construits comme Milō construit ses notifications (§9, « Notifications
    /// iOS ») — et c'est la raison d'être de cette fonction : la même session
    /// reçoit les deux, et deux lectures différentes du même état feraient
    /// sauter la carte d'une version à l'autre à chaque aller-retour.
    ///
    /// - `isPlaying` : `phase == playing`, et rien d'autre — ni le chargement,
    ///   ni la pause, ni « connecté » ;
    /// - `elapsedTime` et `timestamp` : l'ancrage tel quel, `position.ms` à
    ///   l'instant `position.at`. Le système interpole à partir de là, comme
    ///   la formule du fil. Sans ancrage (radio, reprise seule), `0` et
    ///   l'heure de construction ;
    /// - la piste vient de la session, sinon de la reprise
    ///   (`MiloSourceCard.shown`), sinon de la carte de la source ou de Milō
    ///   (`MiloSourceCard`) — la même règle que `build_attributes` côté Milō.
    ///
    /// `nil` quand le volume ne se lit pas : voir `MiloVolumeSpeakers`.
    private static func buildAttributes(from state: MiloAudioState) async -> MiloSessionAttributes? {
        let session = state.session
        let anchor = session?.position

        var track: MiloSessionAttributes.Track?
        if let shown = MiloSourceCard.shown(for: state) {
            let named = MiloSourceCard.named(shown, in: state)
            track = MiloSessionAttributes.Track(
                // L'identifiant change avec ce qui est affiché : sans ça, le
                // système garde la pochette et le titre précédents, faute de
                // savoir que le contenu a changé. Il porte aussi la source, que
                // l'extension relit pour adresser ses commandes (`MiloTrackID`).
                id: named.id,
                title: named.title,
                artist: shown.artist,
                album: shown.album,
                trackNumber: named.trackNumber,
                // Millisecondes côté Milō, secondes côté framework ; une durée
                // inconnue vaut 0, jamais `nil`.
                duration: TimeInterval(shown.durationMs ?? 0) / 1000,
                artworkURL: shown.artwork
            )

            // La déposer avant d'annoncer la session : l'extension la lira sur
            // disque, sans réseau ni délai.
            if let artwork = track?.artworkURL {
                await MiloAPIClient.cacheArtwork(from: artwork)
            }
        } else {
            // Rien n'est nommé — un Mac, un récepteur sans émetteur, une source
            // au repos, aucune source, ou une session connectée sans son titre,
            // son artiste et sa pochette : sa carte, comme le push de Milō.
            let card = MiloSourceCard.card(for: state)
            track = MiloSessionAttributes.Track(
                id: MiloTrackID.make(source: state.source, title: card.title),
                title: card.title,
                artist: card.artist,
                album: nil,
                trackNumber: nil,
                duration: 0,
                artworkURL: card.artwork
            )
            await MiloAPIClient.cacheArtwork(from: card.artwork)
        }

        guard let devices = await buildDevices() else { return nil }

        return MiloSessionAttributes(
            // Place tenue, jamais envoyée telle quelle : `refresh()` la remplace
            // par l'identifiant de la session qu'il tient, seul que
            // `update(_:)` accepte. Celui d'une session ouverte par l'app est
            // minté dans `openSession`, au moment d'ouvrir.
            id: "",
            isPlaying: session?.phase == .playing,
            elapsedTime: anchor.map { TimeInterval($0.ms) / 1000 } ?? 0,
            timestamp: anchor.map { anchorTimestamp.string(from: Date(timeIntervalSince1970: $0.at)) }
                ?? anchorTimestamp.string(from: .now),
            currentTrack: track,
            devices: devices,
            controls: MiloSourceCard.lockScreenControls(for: state)
        )
    }

    /// Avec la fraction de seconde : l'ancrage de Milō la porte (`at` vaut
    /// `1790270000.25`), et la jeter décalerait la tête de lecture d'autant.
    /// `capturedAt` relit les deux formes.
    private static let anchorTimestamp: ISO8601DateFormatter = {
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return formatter
    }()

    /// Un device par client snapcast, sous un nom fixe.
    ///
    /// Les noms par pièce ne servent plus : depuis le 12/10/2026, l'extension
    /// replie ces clients en un seul appareil, `milo-system`, qui porte leur
    /// moyenne et s'appelle « Milō ». Seuls l'identifiant — pour dédupliquer —
    /// et le niveau survivent. `/api/multiroom/state`, qui n'était interrogé
    /// que pour ces noms, ne l'est donc plus : une requête de moins à chaque
    /// construction, pour une valeur que personne ne lisait.
    ///
    /// Le niveau et le filtre viennent tous deux de `/api/volume/state` : il
    /// porte maintenant `volume` (0…1, normalisé par Milō sur ses propres
    /// bornes), `available` et `volume_control`. Prendre les trois à la même
    /// source est ce qui met cette liste d'accord avec celle que Milō pousse
    /// par APNs, et avec la moyenne qu'il appelle son volume global — les
    /// mêmes enceintes exactement, aux mêmes niveaux, sur la même échelle.
    /// Reconvertir `volume_db` ici avec des bornes gardées de notre côté est
    /// précisément ce qui faisait diverger l'app ouverte et l'app endormie.
    private static func buildDevices() async -> [MiloSessionAttributes.Device]? {
        guard let volumeData = try? await MiloAPIClient.get(path: "/api/volume/state"),
              let speakers = MiloVolumeSpeakers.parse(volumeData)
        else { return nil }

        return speakers.map { speaker in
            MiloSessionAttributes.Device(
                id: speaker.id,
                name: "Milō",
                type: "speaker",
                // Le niveau brut, tel que Milō le pousse (`_devices` côté
                // Milō). Le rendu — plancher, valeur optimiste, écart de
                // confirmation — ne se fait qu'une fois, dans l'extension, sur
                // l'appareil système qui porte la moyenne. Le faire ici,
                // client par client, décalait cette moyenne selon que l'app
                // était devant ou endormie : un client à zéro rendu à 0,01
                // suffisait à dépasser ce que `SystemVolumeModel` tient pour un
                // changement venu d'ailleurs, et la barre sautait d'un
                // écrivain à l'autre.
                volume: Float(speaker.volume)
            )
        }
    }

    private static func note(_ message: String) {
        UserDefaults(suiteName: MiloAPIClient.appGroupID)?
            .set(message, forKey: statusKey)
    }
}
