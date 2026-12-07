import AVFoundation
import CallKit
import MediaPlayer
import UIKit
import os

/// La règle pure : ce que chaque changement du volume de l'iPhone dit d'un
/// appui, et quand recentrer.
///
/// Hors de `MiloVolumeButtons`, qui est `@MainActor` et tient UIKit : la règle
/// se teste seule.
///
/// **Le sens se lit contre le dernier niveau vu, jamais contre un niveau qu'on
/// a demandé.** Mesuré sur l'iPhone le 10/11/2026 (01:21) avec une ancre fixe
/// à 0,125 : le cran de l'iPhone y vaut 0,05 et non 1/16, iOS arrondit ce
/// qu'on pose à sa grille (0,125 → 0,15) et ce retour se lisait « + » ; un
/// recentrage sur deux ne prenait pas, et un « + » parti de 0 vers 0,05, sous
/// l'ancre, se lisait « − ». Sur treize appuis, Milō a reçu +12 dB pour +8
/// demandés d'un côté, −4 pour −8 de l'autre. Contre le dernier niveau vu, ni
/// la taille du cran, ni la grille, ni un recentrage perdu n'entrent en jeu.
struct VolumeButtonTracker {

    /// Au-delà, ce n'est pas un bouton : un appui bouge d'un cran (0,05 ou
    /// 1/16). C'est notre recentrage — toujours d'au moins 0,3, du bord vers
    /// le centre —, une autre sortie audio, ou un réglage venu d'ailleurs.
    static let maxPressJump: Float = 0.15

    /// En deçà, rien n'a bougé.
    static let noise: Float = 0.001

    /// La zone où le volume de l'iPhone peut errer sans qu'on y touche, et où on
    /// le ramène quand il en sort. À 0, un « − » ne change rien et iOS ne
    /// signale rien ; à 1, de même pour un « + ». Plusieurs crans de marge : un
    /// doigt rapide enchaîne des appuis avant que le recentrage ne se pose.
    static let low: Float = 0.2
    static let high: Float = 0.8
    static let center: Float = 0.5

    enum Event: Equatable {
        /// Un appui : +1 ou −1.
        case press(Int)
        /// Un saut qui n'est pas un bouton : il devient le nouveau repère.
        case resynced
        case none
    }

    /// Le dernier niveau vu.
    private(set) var level: Float

    init(level: Float) {
        self.level = level
    }

    mutating func observe(_ new: Float) -> Event {
        let delta = new - level
        guard abs(delta) >= Self.noise else { return .none }
        level = new
        guard abs(delta) <= Self.maxPressJump else { return .resynced }
        return .press(delta > 0 ? 1 : -1)
    }

    var needsRecentering: Bool { level < Self.low || level > Self.high }

    /// Les niveaux où recentrer, du préféré au dernier recours : deux à deux
    /// plus éloignés que `maxPressJump`, et tous loin des bords.
    static let recenterTargets: [Float] = [center, 0.3, 0.7]

    /// Le niveau à poser pour recentrer.
    ///
    /// `sliderValue` est ce que croit le curseur de `MPVolumeView`, qui ne suit
    /// le volume réel qu'avec retard : lui poser la valeur qu'il croit déjà
    /// tenir ne fait rien (mesuré le même soir).
    ///
    /// `previous` est le recentrage précédent, peut-être encore en route : s'il
    /// arrive après celui-ci, l'écart entre les deux doit se lire comme un
    /// repère, jamais comme un appui — d'où des cibles distantes de plus que
    /// `maxPressJump`. Avec 0,5 puis 0,55, le second se lisait « + ». Pour la
    /// même raison, la cible est loin du niveau d'où l'on part : de 0,15, un
    /// recentrage à 0,3 se lirait « + ».
    static func recenterTarget(from level: Float, sliderValue: Float, previous: Float?) -> Float {
        recenterTargets.first { target in
            abs(target - level) > maxPressJump
                && abs(target - sliderValue) >= 0.01
                && (previous.map { abs(target - $0) > maxPressJump } ?? true)
        } ?? center
    }
}

/// Les boutons de volume de l'iPhone règlent Milō tant que l'app est au premier
/// plan, que quelque chose joue ou non.
///
/// **Ce n'est pas une API d'Apple, faute d'en avoir une.** `AVCaptureEventInteraction`
/// ne sert qu'aux apps qui filment (« The system sends capture events only to
/// apps that actively use the camera ») et la session Now Playing ne reçoit les
/// boutons qu'écran verrouillé (mesuré le 12/10/2026 : déverrouillé, `route:
/// Speaker`). Reste la technique répandue : une session audio `.ambient` active,
/// qui ne joue rien et ne coupe personne, l'observation de `outputVolume`, et un
/// `MPVolumeView` hors de l'écran qui masque la bulle d'iOS et sert à recentrer
/// le volume de l'iPhone quand il approche d'un bord.
///
/// **Côté Milō, un appui est un geste, pas un niveau** : un cran
/// `step_interface_db` sur `/api/volume/adjust`, comme le −/+ du dock web et du
/// widget. Milō l'applique au niveau qu'il tient à l'arrivée et borne lui-même ;
/// le niveau de l'iPhone ne sert qu'à lire le sens de l'appui, si bien que la
/// proportion cachée d'iOS qui a tant coûté à l'écran verrouillé n'a aucune
/// prise ici.
///
/// Rien n'est capturé, et les boutons restent à l'iPhone, bulle comprise :
/// - hors du premier plan (Centre de contrôle, Face ID, app quittée) ;
/// - quand l'app ne montre pas Milō (`miloShown`) : hors de la maison, les
///   boutons ne régleraient plus rien du tout ;
/// - quand l'iPhone sort en AirPlay : la barre d'un émetteur AirPlay règle déjà
///   le volume de Milō (`backend/sources/airplay/source.py`), et recentrer
///   déplacerait les enceintes ;
/// - quand une autre app joue sur l'iPhone (`secondaryAudioShouldBeSilencedHint`) :
///   les boutons sont à elle.
///
/// En sortie de capture, la sortie audio en cours retrouve le volume qu'elle
/// avait. Une sortie quittée en pleine capture (des AirPods qui se
/// déconnectent) garde le niveau où on l'avait laissée — on ne peut plus rien
/// lui poser — et le retrouve si elle revient pendant que l'app est ouverte.
@MainActor
final class MiloVolumeButtons {

    static let shared = MiloVolumeButtons()

    private let log = Logger(subsystem: "leodurand.Milo-iOS", category: "volume-buttons")
    private let audioSession = AVAudioSession.sharedInstance()
    private let calls = CXCallObserver()

    private var sceneActive = false
    private var miloShown = false
    private weak var window: UIWindow?

    private var volumeView: MPVolumeView?
    private var observation: NSKeyValueObservation?
    private var notificationTokens: [NSObjectProtocol] = []
    private var sessionActive = false

    /// Une interruption (appel, alarme) a commencé et rien n'en a encore
    /// annoncé la fin : on ne réactive pas, pour ne pas reprendre les boutons
    /// à un appel. Levé à sa fin, ou au prochain retour au premier plan — une
    /// fin n'est pas toujours annoncée (appel refusé, Siri).
    private var interrupted = false

    /// Capture en cours : le suivi des niveaux, et la sortie audio sur laquelle
    /// il porte. `nil` hors capture.
    private var tracker: VolumeButtonTracker?
    private var capturedOutput: String?

    /// Chaque capture a son numéro : un rappel KVO déjà en file pour une
    /// capture terminée ne doit rien faire dans la suivante.
    private var generation = 0

    /// Le recentrage en route, et quand il est parti : un seul à la fois, sans
    /// quoi deux poses arrivaient l'une après l'autre et la seconde se lisait
    /// comme un appui.
    private var recentering: (target: Float, sentAt: Date)?
    private static let recenterPatience: TimeInterval = 0.4

    /// Juste après le début d'une capture, `outputVolume` peut encore donner le
    /// niveau d'avant — l'ancienne sortie, ou une pose pas encore arrivée. Ce
    /// qui change pendant ce temps est un repère, jamais un appui.
    private var settleUntil = Date.distantPast
    private static let settleTime: TimeInterval = 0.3

    /// Le volume dû à une sortie : celui de l'utilisateur, et celui où on l'a
    /// laissée quand elle a été quittée en cours de capture.
    private struct Debt {
        var owed: Float
        var left: Float?
    }

    /// Ce qu'on doit rendre à chaque sortie.
    ///
    /// Par sortie, et gardé d'une capture à l'autre tant qu'on ne l'a pas
    /// rendu : à un changement de sortie, la capture repart sans rien rendre —
    /// poser un niveau toucherait la nouvelle sortie, pas l'ancienne — et
    /// relire « le volume de l'utilisateur » à ce moment donnerait celui qu'on
    /// avait nous-mêmes posé. Gardé aussi d'un passage au premier plan à
    /// l'autre : de retour sur une sortie quittée, on la rend si personne n'y a
    /// touché entre-temps (`left`), on oublie la dette sinon.
    private var debts: [String: Debt] = [:]

    /// La dette de la capture en cours vient d'être créée par elle : pendant
    /// la mise en place, elle suit ce que la sortie annonce vraiment.
    private var debtIsFresh = false

    /// Une restitution partie et pas encore constatée. Une capture qui repart
    /// aussitôt (Face ID, un coup d'œil au Centre de contrôle) lirait sinon
    /// notre propre niveau comme celui de l'utilisateur, et le lui rendrait.
    private var restoring: (output: String, level: Float)?

    /// Les crans demandés et pas encore envoyés, et l'envoi en cours.
    private var pendingDelta: Double = 0
    private var sender: Task<Void, Never>?

    private init() {}

    // MARK: - Ce que l'app signale

    func sceneDidBecomeActive(window: UIWindow?) {
        self.window = window
        sceneActive = true
        interrupted = false
        observeAudioNotifications()
        // Installée tout de suite, cachée : elle a le temps de se raccorder au
        // système avant la première capture, qu'un curseur tout neuf ignore.
        _ = installVolumeView()
        evaluate("premier plan")
    }

    func sceneWillResignActive() {
        sceneActive = false
        evaluate("hors du premier plan")
        deactivateAudioSession()
    }

    /// `ViewController.isConnected` : la page de Milō est affichée.
    func setMiloShown(_ shown: Bool) {
        guard shown != miloShown else { return }
        miloShown = shown
        evaluate(shown ? "Milō affiché" : "Milō absent")
    }

    // MARK: - Décision

    /// Pourquoi ne pas capturer maintenant ; `nil` si rien ne s'y oppose.
    private var blocker: String? {
        if !sceneActive { return "hors du premier plan" }
        if !miloShown { return "Milō absent" }
        if !sessionActive { return "session audio inactive" }
        // Pendant un appel, les boutons règlent l'appel — même revenu dans
        // l'app, et même si aucune interruption ne l'a dit.
        if calls.calls.contains(where: { !$0.hasEnded }) { return "appel en cours" }
        #if DEBUG
        // Pour mesurer le comportement d'iOS sans la capture, depuis un test UI.
        if UserDefaults.standard.bool(forKey: "MiloVolumeButtonsOff") { return "désactivé (test)" }
        #endif
        if audioSession.currentRoute.outputs.contains(where: { $0.portType == .airPlay }) {
            return "sortie AirPlay"
        }
        // Une autre app joue un son qui n'est pas mixable : ses boutons. Et non
        // `isOtherAudioPlaying`, qui compte aussi un son mixable (un guidage
        // GPS) et dont la fin n'est annoncée par rien.
        if audioSession.secondaryAudioShouldBeSilencedHint { return "une autre app joue" }
        return nil
    }

    private func evaluate(_ reason: String) {
        // Chaque évènement est une occasion de réactiver une session que rien
        // n'a encore rendue : un premier essai refusé, une interruption finie.
        if sceneActive, miloShown, !sessionActive, !interrupted { activateAudioSession() }

        if let blocker {
            if tracker != nil { stopCapture(because: "\(reason) — \(blocker)") }
        } else if tracker == nil {
            startCapture(because: reason)
        }
    }

    // MARK: - Session audio

    /// `.ambient` : ne joue rien, se mêle aux autres, ne coupe personne et ne
    /// prétend à aucune carte Now Playing. Gardée active tout le premier plan,
    /// même quand on ne capture pas : c'est à une session active qu'iOS envoie
    /// l'avis « une autre app joue / s'est tue », sans lequel on ne saurait pas
    /// quand reprendre.
    private func activateAudioSession() {
        guard !sessionActive else { return }
        do {
            try audioSession.setCategory(.ambient, mode: .default, options: [.mixWithOthers])
            try audioSession.setActive(true)
            sessionActive = true
        } catch {
            trace("session audio refusée : \(error)")
        }
    }

    private func deactivateAudioSession() {
        guard sessionActive else { return }
        sessionActive = false
        do {
            try audioSession.setActive(false)
        } catch {
            trace("désactivation refusée : \(error)")
        }
    }

    private func observeAudioNotifications() {
        guard notificationTokens.isEmpty else { return }
        let center = NotificationCenter.default
        let names: [Notification.Name] = [
            AVAudioSession.routeChangeNotification,
            AVAudioSession.silenceSecondaryAudioHintNotification,
            AVAudioSession.interruptionNotification,
            AVAudioSession.mediaServicesWereResetNotification,
        ]
        notificationTokens = names.map { name in
            center.addObserver(forName: name, object: nil, queue: .main) { [weak self] note in
                MainActor.assumeIsolated { self?.audioChanged(note) }
            }
        }
    }

    private func audioChanged(_ note: Notification) {
        switch note.name {
        case AVAudioSession.interruptionNotification:
            let raw = note.userInfo?[AVAudioSessionInterruptionTypeKey] as? UInt
            if raw == AVAudioSession.InterruptionType.began.rawValue {
                // iOS a désactivé la session : un appel, une alarme.
                sessionActive = false
                interrupted = true
            } else {
                interrupted = false
            }
            evaluate("interruption")

        case AVAudioSession.mediaServicesWereResetNotification:
            // Tout objet audio d'avant est mort, curseur compris : on repart de
            // zéro sans rien rendre — on ne peut plus rien poser. Les niveaux à
            // rendre, eux, restent dus.
            endObservation()
            tracker = nil
            capturedOutput = nil
            volumeView?.removeFromSuperview()
            volumeView = nil
            sessionActive = false
            if sceneActive { _ = installVolumeView() }
            evaluate("services audio relancés")

        case AVAudioSession.routeChangeNotification:
            let previous = note.userInfo?[AVAudioSessionRouteChangePreviousRouteKey]
                as? AVAudioSessionRouteDescription
            let before = previous?.outputs.first?.uid
            // Même sortie (changement de catégorie, reconfiguration) : rien à
            // reprendre, seulement les conditions à relire — AirPlay compris.
            if tracker != nil, before != nil, before != currentOutput {
                outputSwitched()
            } else {
                evaluate("sortie reconfigurée")
            }

        default:
            evaluate("autre app")
        }
    }

    private var currentOutput: String? { audioSession.currentRoute.outputs.first?.uid }

    /// Chaque sortie a son volume : celui qu'on suivait n'est plus celui de
    /// l'iPhone. On lâche sans rien poser, et on reprend un tour plus tard, le
    /// temps que `outputVolume` donne le niveau de la nouvelle sortie.
    private func outputSwitched() {
        guard tracker != nil else { return }
        stopCapture(because: "sortie changée", restore: false)
        DispatchQueue.main.async { [weak self] in
            MainActor.assumeIsolated { self?.evaluate("nouvelle sortie") }
        }
    }

    // MARK: - Capture

    private func startCapture(because reason: String) {
        guard installVolumeView() != nil, let output = currentOutput else {
            trace("pas de curseur système ou pas de sortie : capture impossible")
            return
        }
        volumeView?.isHidden = false
        let level = audioSession.outputVolume
        if let restoring, restoring.output == output {
            debts[output] = Debt(owed: restoring.level)
            self.restoring = nil
            debtIsFresh = false
        } else if let debt = debts[output],
           debt.left.map({ abs(level - $0) <= VolumeButtonTracker.maxPressJump / 4 }) ?? true {
            // Personne n'a touché la sortie depuis qu'on l'a quittée : la
            // dette tient toujours.
            debtIsFresh = false
        } else {
            debts[output] = Debt(owed: level)
            debtIsFresh = true
        }
        tracker = VolumeButtonTracker(level: level)
        capturedOutput = output
        recentering = nil
        settleUntil = Date().addingTimeInterval(Self.settleTime)

        generation += 1
        let current = generation
        observation = audioSession.observe(\.outputVolume, options: [.new]) { [weak self] _, change in
            guard let level = change.newValue else { return }
            // KVO peut rappeler hors du fil principal ; `async` garde l'ordre.
            DispatchQueue.main.async {
                MainActor.assumeIsolated { self?.observed(level, generation: current) }
            }
        }
        trace("capture (\(reason)) : iPhone à \(Self.r(level))")
        // Après la mise en place : un curseur qu'on vient de montrer ignore ce
        // qu'on lui pose dans la foulée, et le niveau lu doit d'abord se
        // confirmer.
        scheduleRecentering(attempt: 0, generation: current)
    }

    private func stopCapture(because reason: String, restore: Bool = true) {
        endObservation()
        guard let tracker else { return }
        self.tracker = nil
        recentering = nil
        let output = capturedOutput
        capturedOutput = nil

        if restore, let output, output == currentOutput, let debt = debts.removeValue(forKey: output) {
            trace("fin de capture (\(reason)) : iPhone rendu à \(Self.r(debt.owed))")
            restoring = (output, debt.owed)
            restoreSystemVolume(debt.owed, output: output, attempt: 0)
        } else {
            if let output { debts[output]?.left = tracker.level }
            trace("fin de capture (\(reason)), rien de rendu")
            hideVolumeViewIfIdle()
        }
    }

    /// Rend le volume, et vérifie qu'iOS a suivi : une pose peut se perdre.
    /// La vue n'est cachée qu'ensuite, pour que le niveau rendu ne fasse pas
    /// apparaître la bulle ; après, elle revient, les boutons étant de nouveau
    /// à l'iPhone.
    private func restoreSystemVolume(_ level: Float, output: String, attempt: Int) {
        setSystemVolume(level)
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.3) { [weak self] in
            MainActor.assumeIsolated {
                guard let self, self.tracker == nil else { return }
                if attempt < 2, self.currentOutput == output,
                   abs(self.audioSession.outputVolume - level) > 0.01 {
                    self.restoreSystemVolume(level, output: output, attempt: attempt + 1)
                    return
                }
                self.restoring = nil
                self.hideVolumeViewIfIdle()
            }
        }
    }

    private func hideVolumeViewIfIdle() {
        DispatchQueue.main.async { [weak self] in
            MainActor.assumeIsolated {
                guard let self, self.tracker == nil else { return }
                self.volumeView?.isHidden = true
            }
        }
    }

    private func endObservation() {
        observation?.invalidate()
        observation = nil
        generation += 1
    }

    private func observed(_ level: Float, generation: Int) {
        guard generation == self.generation, var tracker else { return }
        // La sortie a changé avant que son avis n'arrive : ce niveau est celui
        // de l'autre sortie, pas un appui.
        if currentOutput != capturedOutput {
            outputSwitched()
            return
        }
        // Mise en place : le niveau que la sortie annonce vraiment devient le
        // repère, et, si la capture vient de la créer, la dette.
        if Date() < settleUntil {
            self.tracker = VolumeButtonTracker(level: level)
            if debtIsFresh, let output = capturedOutput { debts[output] = Debt(owed: level) }
            trace("mise en place, iPhone à \(Self.r(level))")
            return
        }
        let event = tracker.observe(level)
        self.tracker = tracker
        switch event {
        case .press(let direction):
            send(Double(direction) * MiloAPIClient.volumeStep(),
                 label: direction > 0 ? "+" : "−", level: level)
            recenterIfNeeded()
        case .resynced:
            // Notre recentrage est arrivé, ou un saut venu d'ailleurs : dans
            // les deux cas, plus rien n'est en route.
            recentering = nil
            trace("repère iPhone à \(Self.r(level))")
            recenterIfNeeded()
        case .none:
            break
        }
    }

    /// Recentre si le volume approche d'un bord, puis vérifie qu'iOS a suivi :
    /// une pose peut se perdre, et au bord le bouton qui pousse vers
    /// l'extérieur ne signalerait plus rien.
    private func recenterIfNeeded() {
        guard writeRecentering() else { return }
        scheduleRecentering(attempt: 1, generation: generation)
    }

    /// Pose un recentrage, un seul à la fois : tant que le précédent n'a pas
    /// eu le temps d'arriver, on n'en pose pas d'autre. Rend `true` si une
    /// pose est partie.
    @discardableResult
    private func writeRecentering() -> Bool {
        guard let tracker, tracker.needsRecentering, Date() >= settleUntil,
              let slider = volumeSlider() else { return false }
        if let recentering, Date().timeIntervalSince(recentering.sentAt) < Self.recenterPatience {
            return false
        }
        let target = VolumeButtonTracker.recenterTarget(from: tracker.level,
                                                        sliderValue: slider.value,
                                                        previous: recentering?.target)
        slider.value = target
        recentering = (target, Date())
        return true
    }

    /// La vérification d'un recentrage, et ses nouvelles tentatives. Une seule
    /// chaîne vit à la fois : celle dont la pose a été devancée par une autre
    /// s'arrête, la plus récente prend le relais.
    private func scheduleRecentering(attempt: Int, generation: Int) {
        let delay = attempt == 0 ? Self.settleTime + 0.05 : Self.recenterPatience + 0.05
        DispatchQueue.main.asyncAfter(deadline: .now() + delay) { [weak self] in
            MainActor.assumeIsolated {
                guard let self, generation == self.generation,
                      self.tracker?.needsRecentering == true else { return }
                guard attempt < 4 else {
                    self.trace("recentrage sans effet : iPhone toujours à \(Self.r(self.tracker?.level ?? -1))")
                    return
                }
                if self.writeRecentering() {
                    self.scheduleRecentering(attempt: attempt + 1, generation: generation)
                }
            }
        }
    }

    /// Pose le volume de l'iPhone par le curseur système, sans que la pose
    /// tombe sur la valeur qu'il croit déjà tenir.
    private func setSystemVolume(_ level: Float) {
        guard let slider = volumeSlider() else { return }
        if abs(slider.value - level) < 0.001 {
            slider.value = level < 0.5 ? level + 0.05 : level - 0.05
        }
        slider.value = level
    }

    /// Un `MPVolumeView` dans la fenêtre, hors de l'écran : iOS ne montre pas
    /// sa bulle de volume tant qu'il y en a un de visible, et son curseur est
    /// le seul moyen de poser le volume de l'iPhone. Caché hors capture, pour
    /// rendre la bulle. Une opacité nulle le ferait tenir pour caché.
    private func installVolumeView() -> UISlider? {
        if let volumeView, volumeView.window != nil { return volumeSlider() }
        guard let window else { return nil }
        let view = MPVolumeView(frame: CGRect(x: -200, y: -200, width: 100, height: 40))
        view.alpha = 0.01
        view.isHidden = tracker == nil
        view.isUserInteractionEnabled = false
        view.accessibilityElementsHidden = true
        window.addSubview(view)
        volumeView = view
        return volumeSlider()
    }

    private func volumeSlider() -> UISlider? {
        volumeView?.subviews.lazy.compactMap { $0 as? UISlider }.first
    }

    // MARK: - Envoi

    /// Ce que `/api/volume/adjust` accepte en une fois ; c'est déjà plus que
    /// toute la course de Milō.
    private static let maxDelta: Double = 60

    /// Cumule les crans et n'en garde qu'une requête en vol : un bouton
    /// maintenu tire une rafale d'appuis, et des requêtes parallèles pouvaient
    /// arriver dans le désordre. Ce qui s'accumule pendant l'envoi part dans la
    /// requête suivante, en une fois.
    private func send(_ delta: Double, label: String, level: Float) {
        pendingDelta += delta
        trace("appui \(label) (iPhone à \(Self.r(level)))")
        guard sender == nil else { return }
        sender = Task { [weak self] in
            while let self, self.pendingDelta != 0 {
                // Le reste au-delà de la borne part dans la requête suivante.
                let delta = min(max(self.pendingDelta, -Self.maxDelta), Self.maxDelta)
                self.pendingDelta -= delta
                let outcome = await Self.adjust(by: delta)
                self.trace("Milō \(delta > 0 ? "+" : "")\(delta) dB → \(outcome)")
            }
            self?.sender = nil
        }
    }

    /// Un échec n'est pas retenté : un cran perdu se rattrape d'un appui, un
    /// cran rejoué en retard surprendrait.
    private nonisolated static func adjust(by delta: Double) async -> String {
        let body: [String: Any] = ["delta_db": delta, "show_bar": true]
        guard let data = try? JSONSerialization.data(withJSONObject: body) else { return "corps invalide" }
        do {
            let response = try await MiloAPIClient.post(path: "/api/volume/adjust", body: data, timeout: 2)
            if let decoded = try? JSONDecoder().decode(VolumeResponse.self, from: response),
               decoded.status == "success", let db = decoded.volume_db {
                // Le niveau que le widget affichera au prochain rechargement.
                UserDefaults(suiteName: MiloAPIClient.appGroupID)?.set(db, forKey: MiloAPIClient.lastVolumeKey)
                return "\(db) dB"
            }
            return "refusé : \(String(decoding: response.prefix(160), as: UTF8.self))"
        } catch {
            return "échec : \(error.localizedDescription)"
        }
    }

    // MARK: - Trace

    /// Le journal système, et en Debug les dernières lignes dans le conteneur
    /// partagé, lisibles depuis le Mac (`devicectl device copy from`). Pas en
    /// Release : un bouton maintenu écrirait le tableau dix fois par seconde,
    /// d'un processus à l'autre.
    private static let traceKey = "milo_volume_buttons_trace"
    private static let traceLimit = 80

    private func trace(_ message: String) {
        log.info("\(message, privacy: .public)")
        #if DEBUG
        let defaults = UserDefaults(suiteName: MiloAPIClient.appGroupID)
        var lines = defaults?.stringArray(forKey: Self.traceKey) ?? []
        let stamp = String(format: "%.3f", Date().timeIntervalSince1970)
        lines.append("\(stamp) \(message)")
        defaults?.set(Array(lines.suffix(Self.traceLimit)), forKey: Self.traceKey)
        #endif
    }

    private static func r(_ level: Float) -> String { String(format: "%.4f", level) }
}
