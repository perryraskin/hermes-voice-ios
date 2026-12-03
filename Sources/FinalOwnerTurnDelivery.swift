struct PhoneActionReply {
    let text: String
    var clarifying = false
}

/// Require a matching finalized owner utterance before and after the one-time host claim.
@MainActor final class FinalOwnerTurnDelivery {
    private var committedFinals = Set<String>()
    private var claiming = false

    func receive(_ ownerTurn: String, currentFinal: @MainActor (String) -> String?,
                 claim: @MainActor () async -> Bool,
                 act: @MainActor () async -> PhoneActionReply) async -> PhoneActionReply? {
        guard !claiming, let final = currentFinal(ownerTurn), !committedFinals.contains(final) else { return nil }
        claiming = true
        defer { claiming = false }
        guard await claim(), !Task.isCancelled, currentFinal(ownerTurn) == final else { return nil }
        committedFinals.insert(final)
        return await act()
    }
}
