import Foundation

/// A small, process-lifetime lyrics cache. Opening the sheet, closing it, and
/// opening it again used to mean another LRCLIB round trip every time; the
/// words and timings of a recording do not change, so the first successful
/// answer is kept. Bounded so a long listening session cannot grow without
/// limit, and never persisted: a cold launch always asks the server once.
final class LyricsCache: @unchecked Sendable {
    static let shared = LyricsCache()

    private let lock = NSLock()
    private var entries: [String: LyricsResponse] = [:]
    private var order: [String] = []
    private let limit = 64

    func response(for trackID: String) -> LyricsResponse? {
        lock.lock()
        defer { lock.unlock() }
        return entries[trackID]
    }

    func store(_ response: LyricsResponse, for trackID: String) {
        lock.lock()
        defer { lock.unlock() }
        if entries[trackID] == nil {
            order.append(trackID)
        }
        entries[trackID] = response
        while order.count > limit, let oldest = order.first {
            order.removeFirst()
            entries.removeValue(forKey: oldest)
        }
    }

    func removeAll() {
        lock.lock()
        defer { lock.unlock() }
        entries.removeAll()
        order.removeAll()
    }
}
