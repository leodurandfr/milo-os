import Foundation
import WidgetKit

/// Enregistrement des tokens APNs auprès de Milō.
///
/// Milō est en LAN pur en entrée, mais joint APNs en sortie : c'est lui le
/// fournisseur, et il lui faut donc savoir à quels tokens s'adresser. Rien ici
/// ne parle à Apple — on ne fait que déposer chez Milō ce qu'iOS nous a donné.
extension MiloAPIClient {

    static let deviceIDKey = "milo_push_device_id"
    static let registeredWidgetTokenKey = "milo_registered_widget_token"
    static let refusedWidgetTokenKey = "milo_refused_widget_token"
    static let refusalDetailKey = "milo_push_refusal_detail"

    /// Nature du token, telle que Milō la range dans son registre.
    ///
    /// Les trois ne se remplacent pas entre eux : `pushToStart` reçoit `start`,
    /// `session` reçoit `update` et `end`, `widget` reçoit `content-changed`.
    enum PushTokenKind: String {
        case widget
        case pushToStart = "push_to_start"
        case session
    }

    /// Environnement APNs déduit de l'entitlement `aps-environment` du build,
    /// pour les trois familles de tokens.
    ///
    /// Les deux tokens du framework `NowPlaying` ont longtemps fait exception :
    /// sous iOS 27.0, mesuré le 19/09/2026 depuis le Pi sur un build Debug, ils
    /// ne passaient qu'en **production** (`mediaremoted` les émettait sous sa
    /// propre identité APNs), et l'app les déclarait ainsi en dur. iOS 27.2 les
    /// a alignés sur l'entitlement — mesuré le 02/11/2026 sur le même build :
    ///
    /// | token de session | sandbox | production       |
    /// |------------------|---------|------------------|
    /// | `808fe546…`      | **200** | `BadDeviceToken` |
    ///
    /// Le push-to-start suit la même règle : refusé en production le même
    /// jour, puis déclaré `sandbox`, il a porté le `start` de la session
    /// `18e3978d` à l'iPhone et à l'iPad, qui ont tous deux rendu leur token de
    /// session dans la seconde.
    ///
    /// Déclarés `production`, Milō les voyait refusés au premier push, les
    /// purgeait comme morts, et plus aucun `update` ne partait : la carte
    /// restait sur la première piste, toutes sources confondues.
    ///
    /// Calculé une fois par processus : le profil ne change pas sous un binaire
    /// qui tourne, et l'extension Now Playing n'a pas à le relire à chaque
    /// enregistrement.
    ///
    /// Jamais deviné : un token de build Debug n'est valide que contre
    /// `api.sandbox.push.apple.com`, et viser le mauvais hôte répond
    /// `BadDeviceToken` — un 400 indiscernable d'un token malformé, sans rien de
    /// visible sur le téléphone. C'est la façon la plus courante dont « le push
    /// ne marche pas » se manifeste, donc on lit la valeur réelle plutôt que de
    /// la déduire d'un `#if DEBUG` qui mentirait sur un build TestFlight.
    ///
    /// Un build sans profil embarqué sur un appareil, c'est un build App Store
    /// ou TestFlight : Apple retire `embedded.mobileprovision` à la signature de
    /// distribution, et les deux visent APNs de production. Ce n'est pas une
    /// supposition mais la seule possibilité — un build qui tourne sur un
    /// appareil sans ce fichier n'a pas pu être signé autrement. Lire `nil`
    /// ici, c'était un widget qui ne s'enregistrerait jamais une fois distribué.
    ///
    /// Retourne `nil` si le profil est illisible, et sur le simulateur, qui n'a
    /// pas d'APNs de production : on n'enregistre alors rien du tout. Milō
    /// refuse un enregistrement sans environnement (422), et il a raison — une
    /// valeur inventée coûterait plus cher qu'une absence.
    ///
    /// **Un bundle disparu n'est pas un build distribué.** Réinstaller l'app
    /// supprime l'ancien dossier du bundle, mais un processus d'extension lancé
    /// avant peut continuer à servir la session — le système le garde (voir
    /// `miloBinaryStamp`). S'il évalue cette valeur pour la première fois
    /// après coup, aucun profil n'est plus lisible, ni le sien ni celui de
    /// l'app, et il en concluait « production ». Mesuré le 08/11/2026 : de
    /// 12:43:40 à 12:44:29, juste après une réinstallation, quatre tokens de
    /// session déclarés `production`, refusés `BadDeviceToken` et purgés par
    /// Milō. La carte ne recevait plus d'`update`, et ça n'est jamais arrivé
    /// ailleurs depuis le 02/11. L'extension évalue donc cette valeur dès son
    /// démarrage (voir `MiloNowPlayingExtension.init`), et un bundle introuvable
    /// donne `nil` : le token reste en attente, et c'est l'app qui le dépose.
    static let apsEnvironment: String? = {
        #if targetEnvironment(simulator)
        guard let data = embeddedMobileProvision() else { return nil }
        return apsEnvironment(profile: data, profilePresent: true, bundlePresent: true)
        #else
        return apsEnvironment(
            profile: embeddedMobileProvision(),
            profilePresent: hasEmbeddedMobileProvision(),
            bundlePresent: FileManager.default.fileExists(atPath: Bundle.main.bundlePath))
        #endif
    }()

    /// La déduction de `apsEnvironment`, sans le système de fichiers.
    ///
    /// - `profile` : les octets du profil embarqué, s'il a pu être lu.
    /// - `profilePresent` : un profil existe-t-il, même illisible ?
    /// - `bundlePresent` : le dossier du bundle qui exécute ce code existe-t-il
    ///   encore ?
    static func apsEnvironment(profile: Data?, profilePresent: Bool, bundlePresent: Bool) -> String? {
        guard let data = profile else {
            // Absent, et non illisible : un profil présent qu'on n'arrive pas
            // à lire peut être de développement. Et un profil n'est absent
            // *par signature* que si le bundle, lui, est bien là.
            return bundlePresent && !profilePresent ? "production" : nil
        }

        // Le fichier est un conteneur CMS signé ; le plist est en clair à
        // l'intérieur. On le découpe aux bornes plutôt que de dépendre de
        // Security.framework pour décoder une signature qui ne nous apprend rien.
        guard let start = data.range(of: Data("<?xml".utf8)),
              let end = data.range(of: Data("</plist>".utf8))
        else { return nil }

        let plistData = data[start.lowerBound..<end.upperBound]
        guard let plist = try? PropertyListSerialization.propertyList(
                  from: plistData, format: nil) as? [String: Any],
              let entitlements = plist["Entitlements"] as? [String: Any],
              let environment = entitlements["aps-environment"] as? String
        else { return nil }

        // Deux vocabulaires pour la même chose : Apple écrit `development` dans
        // l'entitlement, alors que Milō — qui raisonne en hôtes APNs — attend
        // `sandbox`. Transmettre la valeur brute donne un 422 que le client
        // avalait sans rien dire, puisqu'il ne lit que `status`. La traduction
        // vit ici plutôt que côté serveur : c'est nous qui parlons le dialecte
        // des entitlements, Milō n'a pas à le connaître.
        switch environment {
        case "development": return "sandbox"
        case "production": return "production"
        default: return nil
        }
    }

    /// Le profil du bundle courant, puis celui de l'app conteneur en repli.
    ///
    /// Une extension widget porte le sien dans son `.appex`, mais il arrive qu'un
    /// build local n'en embarque pas ; on remonte alors au bundle de l'app, qui
    /// est signé avec un profil de même environnement.
    private static func embeddedMobileProvision() -> Data? {
        provisionCandidates.lazy.compactMap { try? Data(contentsOf: $0) }.first
    }

    private static func hasEmbeddedMobileProvision() -> Bool {
        provisionCandidates.contains { FileManager.default.fileExists(atPath: $0.path) }
    }

    private static var provisionCandidates: [URL] {
        // `.appex` vit dans `<App>.app/PlugIns/` : deux crans au-dessus.
        let containing = Bundle.main.bundleURL
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .appendingPathComponent("embedded.mobileprovision")
        let own = Bundle.main.url(forResource: "embedded", withExtension: "mobileprovision")
        return [own, containing].compactMap { $0 }
    }

    /// Identifiant stable de cette installation, minté une fois puis conservé.
    ///
    /// C'est lui qui permet à Milō de *remplacer* un token plutôt que d'en
    /// accumuler : sans lui, chaque rotation de token laisserait un mort dans le
    /// registre, et Milō pousserait indéfiniment vers des destinations éteintes.
    /// Il vit dans l'app group pour que l'app et le widget déclarent la même
    /// installation — deux identifiants donneraient deux appareils à Milō.
    static func deviceID() -> String {
        let defaults = UserDefaults(suiteName: appGroupID)
        if let existing = defaults?.string(forKey: deviceIDKey), !existing.isEmpty {
            return existing
        }
        let fresh = UUID().uuidString
        defaults?.set(fresh, forKey: deviceIDKey)
        return fresh
    }

    /// Verdict d'un enregistrement, et surtout : faut-il réessayer.
    ///
    /// La distinction est la seule chose qui sépare un rattrapage d'une boucle.
    /// Un 4xx est un jugement sur la requête elle-même — la rejouer dépense des
    /// lancements pour un résultat qui ne peut pas changer. Une panne réseau est
    /// transitoire et mérite exactement le contraire.
    enum PushRegistrationOutcome {
        case registered
        /// Milō a refusé la requête pour sa forme. `detail` porte ce qu'il
        /// reproche — le 422 nomme le champ et les valeurs admises.
        case refused(String)
        /// Milō n'a pas répondu, ou a échoué de son côté. Réessayer a du sens.
        case unavailable
    }

    /// Ce que l'extension n'a pas pu enregistrer elle-même.
    ///
    /// L'extension est le seul endroit d'où le token d'une session est lisible,
    /// et le plus mauvais d'où le poster. Son processus vit quelques
    /// millisecondes, et elle n'atteint Milō que par `milo.local` : la connexion
    /// directe à l'IP lui est refusée — `Path was denied by NECP policy`, et le
    /// second essai ne passe pas davantage, mesuré `ip=KO(-1009) ip2=KO(-1009)`
    /// le 19/09/2026. Il ne lui reste que la résolution mDNS, qui répond en 2 ms
    /// la plupart du temps et jamais de temps en temps.
    ///
    /// Ce que coûtait cet échec : `token 8a3983dc rotation → unavailable` à
    /// 18:13:49, puis Milō déclarant la session inadressable et en ouvrant une
    /// rivale à 18:15:25. Le téléphone tenait alors deux sessions, le système en
    /// affichait une et Milō nourrissait l'autre, et les commandes tombaient sur
    /// une session sans objet vivant derrière — « Completed command » en 23 ms
    /// sans que rien de notre code ne s'exécute.
    ///
    /// L'extension écrit donc, et l'app poste. Une écriture dans le conteneur
    /// partagé ne peut pas échouer sur un réseau qu'elle n'emprunte pas, et
    /// l'app est un processus long qui atteint Milō de façon fiable.
    static let pendingSessionTokenKey = "milo_pending_session_token"

    /// Dépose le couple à enregistrer. Appelé par l'extension, synchrone.
    static func notePendingSessionToken(_ token: Data, sessionID: String) {
        let hex = token.map { String(format: "%02x", $0) }.joined()
        UserDefaults(suiteName: appGroupID)?
            .set("\(sessionID)/\(hex)", forKey: pendingSessionTokenKey)
    }

    /// Retire le couple déposé, **s'il est toujours celui-là**.
    ///
    /// Appelé par l'extension quand son propre envoi a abouti, et par l'app
    /// après le sien. Les deux processus écrivent la même clé : effacer sans
    /// comparer, c'était perdre un token plus récent déposé pendant l'attente
    /// réseau. Ne pas effacer du tout, c'était laisser l'app réenregistrer, au
    /// retour au premier plan, le token d'une session finie depuis longtemps.
    /// `UserDefaults` n'offre pas de comparaison atomique : la fenêtre qui
    /// reste se compte entre une lecture et une écriture, plus pendant un POST.
    static func clearPendingSessionToken(ifStill raw: String) {
        let defaults = UserDefaults(suiteName: appGroupID)
        if defaults?.string(forKey: pendingSessionTokenKey) == raw {
            defaults?.removeObject(forKey: pendingSessionTokenKey)
        }
    }

    /// Ce que l'app tient vraiment, dit à Milō pour qu'il puisse lâcher le reste.
    ///
    /// Un token de session survit à sa session, et **rien du côté de Milō ne
    /// peut voir la différence** : APNs accepte, répond 200, et le téléphone
    /// jette la charge utile en silence faute de session derrière. Mesuré le
    /// 19/09/2026 — `Code=35 "Could not find the specified now playing client"`
    /// sur le téléphone à 18:35:23, et `session 2eb3b71b adopted (was None)`
    /// chez Milō à 18:39:39, sur la même session. Milō a continué de la nourrir
    /// indéfiniment sans jamais rouvrir : `_start_session` n'est pas atteint
    /// tant qu'un token existe.
    ///
    /// L'app est la seule à savoir, et elle sait : `reconcileSession` énumère
    /// les sessions vivantes à chaque passe. Une liste vide est une information
    /// — c'est même celle qui compte le plus, puisqu'elle retire un fantôme.
    /// Ce qui ne dit rien, c'est une app qui ne tourne pas ; et une app qui ne
    /// tourne pas n'appelle pas ceci.
    ///
    /// N'est postée que lorsqu'elle change : à deux secondes de cadence, la
    /// répéter serait une requête par passe pour ne rien apprendre. La dernière
    /// envoyée est retenue en mémoire et non dans le conteneur partagé — au
    /// prochain lancement, redire une fois ce que Milō sait déjà est le bon
    /// prix pour ne jamais rester sur un état qu'on croit avoir transmis.
    private nonisolated(unsafe) static var lastReportedSessions: String?

    static func reportLiveSessions(_ sessionIDs: [String]) async {
        let signature = sessionIDs.sorted().joined(separator: ",")
        guard signature != lastReportedSessions else { return }

        let body: [String: Any] = ["device_id": deviceID(), "session_ids": sessionIDs]
        guard let url = URL(string: baseURL() + "/api/push/sessions"),
              let payload = try? JSONSerialization.data(withJSONObject: body)
        else { return }

        var request = URLRequest(url: url)
        request.httpMethod = "POST"
        request.timeoutInterval = 3
        request.cachePolicy = .reloadIgnoringLocalAndRemoteCacheData
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = payload

        // Le code HTTP est lu, et `MiloAPIClient.post` ne le lit pas : il rend
        // le corps quel que soit le statut. Un Milō antérieur à cette route
        // répond 404, et s'en contenter armerait la garde ci-dessous — le
        // rapport se tairait alors jusqu'au prochain changement de session,
        // c'est-à-dire, pour un fantôme, jamais. C'est le même piège que celui
        // consigné au-dessus de `registerPushToken`, et il se referme de la
        // même façon.
        guard let (_, response) = try? await lanData(for: request),
              (response as? HTTPURLResponse)?.statusCode == 200
        else { return }

        // Retenu seulement après coup : une panne réseau doit pouvoir être
        // rejouée.
        lastReportedSessions = signature
    }

    /// Poste ce que l'extension a déposé. Appelé par l'app, à chaque passe.
    ///
    /// N'efface qu'en cas de succès : un refus de forme comme une panne réseau
    /// doivent pouvoir être rejoués, sinon l'enregistrement d'une session serait
    /// perdu pour de bon sur un seul échec — la panne qu'on répare ici.
    static func drainPendingSessionToken() async {
        let defaults = UserDefaults(suiteName: appGroupID)
        guard let raw = defaults?.string(forKey: pendingSessionTokenKey),
              let separator = raw.firstIndex(of: "/")
        else { return }

        let sessionID = String(raw[raw.startIndex..<separator])
        let hex = String(raw[raw.index(after: separator)...])
        guard !sessionID.isEmpty, let token = Data(hexString: hex) else {
            defaults?.removeObject(forKey: pendingSessionTokenKey)
            return
        }

        if case .registered = await registerPushToken(
            token, kind: .session, sessionID: sessionID) {
            clearPendingSessionToken(ifStill: raw)
        }
    }

    /// La consigne « ce token est déjà enregistré », datée du démarrage.
    ///
    /// Le token seul ne suffisait pas. Un redémarrage détruit les sessions du
    /// téléphone sans rien changer au token du widget, si bien que la consigne
    /// tenait toujours et que plus aucun POST ne partait — Milō n'avait donc
    /// aucune occasion d'apprendre le redémarrage. Y joindre l'heure de
    /// démarrage fait repartir **exactement un** POST par redémarrage, sur la
    /// première timeline que WidgetKit accorde, et c'est lui qui porte la
    /// nouvelle. Le widget tourne sans que l'app soit lancée ; c'est tout
    /// l'intérêt de le faire passer par là.
    static func widgetStamp(_ hex: String) -> String { "\(hex)/\(Int(bootTime()))" }

    /// Depuis quand ce téléphone est allumé, en secondes Unix.
    ///
    /// C'est la seule chose que le téléphone puisse dire à Milō pour lui
    /// apprendre que ses sessions ont disparu, et elle ne coûte rien.
    ///
    /// Un redémarrage détruit toutes les sessions Now Playing, et **rien ne
    /// l'annonce** : Milō garde en mémoire une session qu'il croit vivante et
    /// continue de lui pousser des `update` qu'APNs accepte — 200, destination
    /// inexistante, aucune erreur nulle part. Mesuré le 19/09/2026 : téléphone
    /// redémarré avec la musique en cours, plus rien sur l'écran verrouillé, et
    /// pas un seul `start` envoyé.
    ///
    /// Le téléphone ne peut pas se réparer lui-même : `RemoteMediaSession` est
    /// `@available(iOSApplicationExtension, unavailable)`, donc ni le widget ni
    /// l'extension ne peuvent ouvrir ni adopter une session — seule l'app au
    /// premier plan le peut. Il peut en revanche *signaler*, et ce champ voyage
    /// dans un POST qui partait déjà.
    ///
    /// `KERN_BOOTTIME` plutôt qu'un identifiant tiré au sort et rangé quelque
    /// part : la valeur est fournie par le noyau, la même pour tous les
    /// processus du bundle, et elle survit à ce que nous n'écrivons pas.
    static func bootTime() -> Double {
        var boot = timeval()
        var size = MemoryLayout<timeval>.stride
        var mib: [Int32] = [CTL_KERN, KERN_BOOTTIME]
        guard sysctl(&mib, 2, &boot, &size, nil, 0) == 0 else { return 0 }
        return Double(boot.tv_sec)
    }

    /// Le couple (session, token) déjà déposé avec succès.
    ///
    /// Écrite par l'extension, effacée par l'app à son lancement : la garde
    /// d'idempotence de `MiloRemoteSession` vit dans le conteneur partagé, donc
    /// plus longtemps que le registre d'en face, et un registre perdu côté Milō
    /// la laisserait fermée pour toujours. La clé est déclarée ici parce que les
    /// deux cibles la touchent et qu'aucune ne voit le code de l'autre.
    static let sessionTokenStampKey = "milo_session_token_stamp"

    /// Dépose un token chez Milō. Idempotent : à appeler à chaque lancement.
    ///
    /// `sessionID` est requis pour `.session` et interdit ailleurs — Milō répond
    /// 422 sur un désaccord, plutôt que d'enregistrer quelque chose d'ambigu.
    ///
    /// Le code HTTP est lu, et pas seulement `status`. Ne lire que `status`
    /// rendait un 422 indiscernable d'une panne réseau : c'est ainsi qu'un
    /// `environment` refusé est resté invisible, route correcte, méthode
    /// correcte, champ correct, valeur rejetée — et le contrat au vert, puisqu'il
    /// prouve l'existence des routes et non les valeurs qu'on met dans un corps.
    static func registerPushToken(_ token: Data,
                                  kind: PushTokenKind,
                                  sessionID: String? = nil) async -> PushRegistrationOutcome {
        let hex = token.map { String(format: "%02x", $0) }.joined()

        guard let environment = apsEnvironment else {
            // Le profil est illisible (simulateur). Rien d'utile à envoyer, et
            // rien qu'un réessai corrigerait sur ce build.
            return .refused("aps-environment illisible")
        }

        var body: [String: Any] = [
            "token": hex,
            "kind": kind.rawValue,
            "environment": environment,
            "device_id": deviceID(),
            "boot_time": bootTime()
        ]
        if let sessionID { body["session_id"] = sessionID }

        guard let url = URL(string: baseURL() + "/api/push/tokens"),
              let payload = try? JSONSerialization.data(withJSONObject: body)
        else { return .refused("requête impossible à construire") }

        var request = URLRequest(url: url)
        request.httpMethod = "POST"
        request.timeoutInterval = 3
        request.cachePolicy = .reloadIgnoringLocalAndRemoteCacheData
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = payload

        guard let (data, response) = try? await lanData(for: request),
              let http = response as? HTTPURLResponse
        else { return .unavailable }

        if http.statusCode == 200,
           let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
           json["status"] as? String == "success" {
            return .registered
        }

        // Tous les 4xx ne sont pas des jugements sur la requête.
        //
        // Un **404** dit que la route n'existe pas sur *ce* Milō — un backend
        // antérieur à `/api/push/tokens`. C'est précisément le cas que
        // `reconcileWidgetPushToken` existe pour rattraper : le ranger parmi les
        // refus définitifs condamnait le widget à rester muet même après la mise
        // à jour du backend, puisque plus rien ne réessayait. **408** et **429**
        // sont transitoires par définition.
        //
        // Restent les vrais refus de forme — 400, 422 — qu'un réessai ne
        // corrigera jamais.
        if [404, 408, 429].contains(http.statusCode) { return .unavailable }
        guard (400..<500).contains(http.statusCode) else { return .unavailable }

        // Le corps du 422 nomme le champ fautif et les valeurs admises. Le garder
        // tel quel : reformuler ferait perdre la seule information exploitable.
        let detail = String(data: data, encoding: .utf8) ?? ""
        return .refused("HTTP \(http.statusCode) \(detail)")
    }

    /// Enregistre le token du widget, en retenant le verdict.
    ///
    /// Un token déjà accepté ne coûte rien. Un token déjà refusé n'est pas
    /// rejoué : c'est ce qui empêche le rattrapage de la timeline de devenir une
    /// boucle contre un serveur qui a déjà dit non. Un token neuf lève la
    /// consigne — le refus portait sur l'ancien, pas sur l'app.
    ///
    /// Sérialisé, parce que la garde n'est pas atomique : lire la consigne, aller
    /// sur le réseau, puis écrire le verdict laisse une fenêtre où un second
    /// appel passe aussi. Le lancement et le retour d'inscription APNs arrivent
    /// justement ensemble — mesuré contre un serveur de test, deux POST
    /// identiques pour un seul lancement.
    static func registerWidgetToken(_ token: Data) async {
        await WidgetTokenRegistrar.register(token)
    }

    /// Retire un token du registre — quand la dernière instance d'un widget
    /// disparaît, par exemple. Milō répond 404 s'il ne le détenait pas, ce qui
    /// n'est pas une erreur de notre point de vue.
    @discardableResult
    static func unregisterPushToken(_ token: Data) async -> Bool {
        let hex = token.map { String(format: "%02x", $0) }.joined()

        // Oublier le verdict **avant** de partir sur le réseau, et quel que soit
        // ce que Milō répondra.
        //
        // `registerWidgetToken` ne réenvoie pas un token dont il a noté qu'il
        // était déjà enregistré. Garder cette note après avoir retiré le token
        // rendait le retrait irréversible : reposer le widget rend le *même*
        // token, que la note fait alors tenir pour déjà connu — et il ne repart
        // jamais. Le push widget restait mort jusqu'à la réinstallation.
        //
        // Effacer inconditionnellement est le choix sûr : si le DELETE échoue,
        // on aura au pire un POST de plus, que Milō traite de façon idempotente.
        let defaults = UserDefaults(suiteName: appGroupID)
        if defaults?.string(forKey: registeredWidgetTokenKey)?.hasPrefix(hex) == true {
            defaults?.removeObject(forKey: registeredWidgetTokenKey)
        }
        if defaults?.string(forKey: refusedWidgetTokenKey) == hex {
            defaults?.removeObject(forKey: refusedWidgetTokenKey)
            defaults?.removeObject(forKey: refusalDetailKey)
        }

        guard let url = URL(string: baseURL() + "/api/push/tokens/\(hex)") else { return false }
        var request = URLRequest(url: url)
        request.httpMethod = "DELETE"
        request.timeoutInterval = 3
        request.cachePolicy = .reloadIgnoringLocalAndRemoteCacheData
        guard let (_, response) = try? await lanData(for: request),
              let http = response as? HTTPURLResponse else { return false }
        return http.statusCode == 200 || http.statusCode == 404
    }

    /// Rattrape un enregistrement de token qui n'a pas abouti.
    ///
    /// `pushTokenDidChange` n'est appelé que lorsque le token *change*. Si Milō
    /// était injoignable à ce moment-là — redémarrage, Wi-Fi absent, backend plus
    /// ancien que la route — l'enregistrement est perdu pour de bon : rien ne
    /// rappellera le handler tant que le token reste le même, et le widget
    /// resterait muet indéfiniment.
    ///
    /// La timeline, elle, repasse régulièrement. On s'en sert pour reposer la
    /// question à Milō tant qu'il n'a pas confirmé. `registerWidgetToken` décide
    /// seul s'il y a lieu de redemander : un token déjà accepté, comme un token
    /// déjà refusé pour sa forme, ne coûte aucune requête.
    @available(iOS 26.0, *)
    static func reconcileWidgetPushToken() async {
        guard let info = await WidgetCenter.shared.currentPushInfo else { return }
        await registerWidgetToken(info.token)
    }
}


/// Enregistre le token widget, un appel à la fois.
///
/// La garde de `perform` n'est pas atomique : lire la consigne, aller sur le
/// réseau, puis écrire le verdict laisse une fenêtre où un second appel passe
/// aussi. Mesuré contre un serveur de test — deux POST identiques pour un
/// lancement, parce que les deux avaient lu la consigne avant que l'un écrive
/// son verdict. `SerialFlights` fait attendre chacun la fin du précédent : le
/// suivant relit alors la consigne que le premier vient d'écrire et s'arrête
/// sans rien envoyer. Dans le widget, `pushTokenDidChange` et plusieurs
/// `getTimeline` peuvent tomber ensemble ; au lancement de l'app, le retour
/// d'inscription APNs et le rattrapage aussi.
private enum WidgetTokenRegistrar {
    static let flights = SerialFlights()

    static func register(_ token: Data) async {
        await flights.run { await perform(token) }
    }

    /// Lit la consigne, interroge Milō, écrit le verdict.
    private static func perform(_ token: Data) async {
        let hex = token.map { String(format: "%02x", $0) }.joined()
        let stamp = MiloAPIClient.widgetStamp(hex)
        let defaults = UserDefaults(suiteName: MiloAPIClient.appGroupID)

        guard defaults?.string(forKey: MiloAPIClient.registeredWidgetTokenKey) != stamp,
              defaults?.string(forKey: MiloAPIClient.refusedWidgetTokenKey) != hex
        else { return }

        switch await MiloAPIClient.registerPushToken(token, kind: .widget) {
        case .registered:
            defaults?.set(stamp, forKey: MiloAPIClient.registeredWidgetTokenKey)
            defaults?.removeObject(forKey: MiloAPIClient.refusedWidgetTokenKey)
            defaults?.removeObject(forKey: MiloAPIClient.refusalDetailKey)
        case .refused(let detail):
            // Consigné plutôt que tu : sans cette trace, un désaccord de forme
            // reste aussi muet que celui qu'on vient de passer des heures à
            // trouver.
            defaults?.set(hex, forKey: MiloAPIClient.refusedWidgetTokenKey)
            defaults?.set(detail, forKey: MiloAPIClient.refusalDetailKey)
        case .unavailable:
            break // Milō est peut-être éteint : la timeline repassera.
        }
    }
}


/// Exécute des travaux un par un, dans l'ordre d'arrivée.
///
/// Chaque travail est enchaîné derrière le précédent : il attend sa fin, puis
/// s'exécute. Il n'y a ni boucle ni tentative « en vol » à effacer.
///
/// C'est voulu. La version précédente bouclait tant qu'une tentative était
/// retenue, et ne l'effaçait que depuis son lanceur. Or attendre une tâche
/// déjà terminée rend la main sans suspendre : un appelant qui reprenait avant
/// le lanceur bouclait sans fin en gardant l'acteur, et le lanceur ne revenait
/// jamais. Mesuré sur l'iPhone le 10/11/2026 : un cœur à 100 % tant que l'app
/// vivait (rapports `cpu_resource` depuis le 01/11). Une chaîne ne peut pas
/// tourner à vide.
///
/// L'acteur ne protège que la lecture et l'écriture de `tail`, faites sans
/// `await` entre elles : deux appels ne peuvent pas s'accrocher au même maillon.
actor SerialFlights {
    private var tail: Task<Void, Never>?

    func run(_ work: @escaping @Sendable () async -> Void) async {
        let previous = tail
        let task = Task {
            await previous?.value
            await work()
        }
        tail = task
        await task.value
    }
}

extension Data {
    /// L'inverse de `map { String(format: "%02x", $0) }.joined()`, qui est la
    /// forme sous laquelle un token voyage partout ici.
    ///
    /// Chaque caractère est vérifié d'abord : `UInt8(_:radix:)` accepte un signe
    /// en tête, si bien que « +f » passait pour l'octet 0x0f.
    init?(hexString: String) {
        let characters = Array(hexString)
        guard characters.count % 2 == 0, characters.allSatisfy(\.isHexDigit) else { return nil }
        var bytes = [UInt8]()
        bytes.reserveCapacity(characters.count / 2)
        for index in stride(from: 0, to: characters.count, by: 2) {
            guard let byte = UInt8(String(characters[index...index + 1]), radix: 16)
            else { return nil }
            bytes.append(byte)
        }
        self.init(bytes)
    }
}
