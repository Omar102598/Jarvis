import Foundation
import CoreLocation
import NetworkExtension

/// Home presence — the reliable arrival signal Jarvis can't get from one indoor
/// camera. Uses THREE layers so a single failure (e.g. iOS terminating the app)
/// doesn't lose an arrival:
///   1. Region monitoring (CLCircularRegion) — entry/exit while backgrounded.
///   2. Significant-Location-Change — relaunches a *terminated* app far more
///      reliably than region monitoring, and self-heals presence from distance.
///   3. On launch/foreground: requestState → self-heal a MISSED arrival (the app
///      was killed while you were out, so no entry event fired on your return).
///   + Wi-Fi: joining your home network also counts as home.
/// Posts are de-duped (only on change). Set home once from Settings.
final class LocationManager: NSObject, ObservableObject, CLLocationManagerDelegate {
    static let shared = LocationManager()

    private let manager = CLLocationManager()
    private let regionId = "jarvis.home"
    private let radius: CLLocationDistance = 120   // meters — covers an apartment complex

    @Published var authorized = false
    @Published var homeSet = false
    @Published var status = "not set"

    /// Distinguishes the one-shot "set home" fix from ongoing SLC updates.
    private var isSettingHome = false

    /// Event currently being delivered, so repeated self-heals (launch,
    /// foreground, SLC, requestState) don't pile up concurrent POSTs for it.
    private var inFlight: String?

    override init() {
        super.init()
        manager.delegate = self
        manager.desiredAccuracy = kCLLocationAccuracyHundredMeters
        homeSet = homeCoordinate != nil
    }

    // MARK: Persisted state

    private var homeCoordinate: CLLocationCoordinate2D? {
        get {
            let d = UserDefaults.standard
            guard d.object(forKey: "homeLat") != nil else { return nil }
            return CLLocationCoordinate2D(latitude: d.double(forKey: "homeLat"),
                                          longitude: d.double(forKey: "homeLon"))
        }
        set {
            let d = UserDefaults.standard
            if let c = newValue {
                d.set(c.latitude, forKey: "homeLat")
                d.set(c.longitude, forKey: "homeLon")
            } else {
                d.removeObject(forKey: "homeLat")
                d.removeObject(forKey: "homeLon")
            }
        }
    }

    /// Home Wi-Fi SSID, captured when home is set (needs the "Access WiFi
    /// Information" capability to read; harmlessly nil without it).
    private var homeSSID: String? {
        get { UserDefaults.standard.string(forKey: "homeSSID") }
        set { UserDefaults.standard.set(newValue, forKey: "homeSSID") }
    }

    /// Last presence we posted ("arrived"/"left") — for de-dup + self-heal.
    private var lastPosted: String? {
        get { UserDefaults.standard.string(forKey: "lastPresence") }
        set { UserDefaults.standard.set(newValue, forKey: "lastPresence") }
    }

    // MARK: Public API

    /// Begin monitoring (call at launch and on foreground). Requests Always auth,
    /// starts all layers, and self-heals a missed arrival.
    func start() {
        manager.requestAlwaysAuthorization()
        if homeCoordinate != nil { beginMonitoring() }
        checkWiFiArrival()
    }

    /// Re-evaluate on app foreground — catches an arrival the geofence missed.
    func refreshOnForeground() {
        guard let home = homeCoordinate,
              CLLocationManager.isMonitoringAvailable(for: CLCircularRegion.self) else { return }
        let region = CLCircularRegion(center: home, radius: radius, identifier: regionId)
        manager.requestState(for: region)   // → didDetermineState → self-heal
        checkWiFiArrival()
    }

    /// Capture the phone's current spot (and Wi-Fi) as "home" and start monitoring.
    func setHomeToCurrentLocation() {
        status = "getting location…"
        isSettingHome = true
        manager.requestWhenInUseAuthorization()
        manager.requestLocation()
        currentSSID { [weak self] ssid in if let s = ssid { self?.homeSSID = s } }
    }

    private func beginMonitoring() {
        guard let home = homeCoordinate,
              CLLocationManager.isMonitoringAvailable(for: CLCircularRegion.self) else { return }
        manager.monitoredRegions.forEach { manager.stopMonitoring(for: $0) }
        let region = CLCircularRegion(center: home, radius: radius, identifier: regionId)
        region.notifyOnEntry = true
        region.notifyOnExit = true
        manager.startMonitoring(for: region)
        // Backstop: SLC relaunches a terminated app far more reliably than region
        // monitoring alone (which stops firing if the app is force-quit).
        manager.startMonitoringSignificantLocationChanges()
        manager.requestState(for: region)   // self-heal current state on start
        homeSet = true
        status = "monitoring home"
    }

    // MARK: CLLocationManagerDelegate

    func locationManagerDidChangeAuthorization(_ mgr: CLLocationManager) {
        let s = mgr.authorizationStatus
        authorized = (s == .authorizedAlways || s == .authorizedWhenInUse)
        if s == .authorizedAlways, homeCoordinate != nil { beginMonitoring() }
    }

    func locationManager(_ mgr: CLLocationManager, didUpdateLocations locs: [CLLocation]) {
        guard let loc = locs.last else { return }
        if isSettingHome {
            isSettingHome = false
            homeCoordinate = loc.coordinate
            status = "home set ✓"
            beginMonitoring()
            return
        }
        // An SLC update — self-heal presence from actual distance to home.
        evaluatePresence(from: loc)
    }

    func locationManager(_ mgr: CLLocationManager, didEnterRegion region: CLRegion) {
        guard region.identifier == regionId else { return }
        status = "home"
        post("arrived")
    }

    func locationManager(_ mgr: CLLocationManager, didExitRegion region: CLRegion) {
        guard region.identifier == regionId else { return }
        status = "away"
        post("left")
    }

    func locationManager(_ mgr: CLLocationManager, didDetermineState state: CLRegionState,
                         for region: CLRegion) {
        guard region.identifier == regionId else { return }
        // THE fix for a missed arrival: launched/woke inside home but we last
        // posted "left" → post "arrived" now.
        // Arrivals only. requestState runs on every app open, and indoors iOS's
        // first rough fix can land outside the 120m circle: reporting that as
        // "left" turned the lamps off each time the app opened at home
        // (2026-12-04). Real departures come from didExitRegion and SLC.
        if state == .inside {
            status = "home"
            post("arrived")
        }
    }

    func locationManager(_ mgr: CLLocationManager, didFailWithError error: Error) {
        status = "location error"
    }

    // MARK: Self-heal helpers

    private func evaluatePresence(from loc: CLLocation) {
        guard let home = homeCoordinate else { return }
        let d = loc.distance(from: CLLocation(latitude: home.latitude, longitude: home.longitude))
        if d <= radius {
            status = "home"; post("arrived")
        } else if d - max(loc.horizontalAccuracy, 0) > radius {
            // Only call it a departure when even the fix's error margin can't
            // put us inside: a fuzzy indoor fix isn't proof we left.
            status = "away"; post("left")
        }
    }

    // MARK: Wi-Fi

    /// If we're on the saved home network, treat it as an arrival.
    func checkWiFiArrival() {
        guard let home = homeSSID else { return }
        currentSSID { [weak self] ssid in
            if let s = ssid, s == home {
                self?.status = "home (wifi)"
                self?.post("arrived")
            }
        }
    }

    /// Current Wi-Fi SSID (nil without the Access-WiFi-Information capability).
    private func currentSSID(_ completion: @escaping (String?) -> Void) {
        NEHotspotNetwork.fetchCurrent { network in
            DispatchQueue.main.async { completion(network?.ssid) }
        }
    }

    // MARK: Backend (de-duped — only post on a real state change)

    private func post(_ event: String) {
        guard lastPosted != event, inFlight != event else { return }
        inFlight = event
        Task { [weak self] in
            let delivered = await Self.postPresence(event)
            await MainActor.run {
                guard let self else { return }
                // Only remember the event once the server has actually taken it.
                // Recording it up-front is what stranded away-mode for hours: the
                // arrival POST failed, lastPosted advanced to "arrived" anyway,
                // and because lastPosted is persisted the de-dup guard then
                // blocked every retry all three self-heal layers attempted — the
                // recovery path disarmed by the failure it exists to recover from.
                // Sentry, still reading away, reported the resident on his own
                // couch as an intruder three times that evening.
                if delivered { self.lastPosted = event }
                if self.inFlight == event { self.inFlight = nil }
            }
        }
    }

    /// POSTs the event, reporting whether the server confirmed it.
    ///
    /// Retries briefly because arriving home is exactly when the phone hands off
    /// from cellular to Wi-Fi, so the first attempt can land in a dead moment —
    /// the single likeliest way for an arrival to go missing. Kept short on
    /// purpose: a region-monitoring wake only gets a few seconds of background
    /// time, and an unfinished retry is worth less than leaving lastPosted
    /// untouched so the next self-heal can try again with a clean slate.
    private static func postPresence(_ event: String) async -> Bool {
        // Simulator location is Cupertino: a "left" from a dev build would run
        // the real departure scene (lamps off) and set away mode.
        if JarvisConfig.isSimulator { return false }
        guard let url = URL(string: "\(JarvisConfig.serverURL)/presence/location") else { return false }
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        if !JarvisConfig.apiKey.isEmpty {
            req.setValue(JarvisConfig.apiKey, forHTTPHeaderField: "X-API-Key")
        }
        req.httpBody = try? JSONSerialization.data(withJSONObject: ["event": event])
        req.timeoutInterval = 8

        for delay in [UInt64(0), 1_500_000_000, 4_000_000_000] {
            if delay > 0 { try? await Task.sleep(nanoseconds: delay) }
            if let (_, resp) = try? await URLSession.shared.data(for: req),
               let http = resp as? HTTPURLResponse,
               (200..<300).contains(http.statusCode) {
                return true
            }
        }
        return false
    }
}
