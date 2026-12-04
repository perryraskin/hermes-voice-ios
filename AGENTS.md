# Hermes Voice iOS

Before meaningful product or code changes, use the Markbase connection to list workspace `hermes-voice-ios` and read `_markbase.md`, `Architecture.md`, `PRD.md`, `Tasks.md` and relevant recent decisions. The workspace is the source of truth for specifications and rationale; verify implementation claims against the current Git branch.

Interpret spoken requests with the model and the context needed for the task, including live inventory when relevant. Keep safety in the finalized-transcript gate and explicit capability validation. Do not require memorized wording, exact device labels, phrase lists, or name tables. Measure interpretation quality against varied natural speech. Apply this to lights, navigation, weather, reminders, and any resumed timer work.

After a meaningful change, update affected Markbase docs and add a dated changelog entry before handing back. Record actual validation and distinguish simulator results from physical iPhone/CarPlay evidence. Keep internal workspace documents, drafts, credentials, machine-specific configuration and routine QA screenshot files out of Git. Use hosted screenshot links for QA; the curated, synthetic public README gallery in docs/images is explicitly requested and may be committed. Do not replace human-authored decisions with inferred code behavior.

Documentation updates are tied to meaningful project changes; there is no recurring AI polling task. Keep Markbase's repository status consistent with published commits and distinguish unmerged work. This does not authorize publishing uncommitted work. If Markbase is unavailable, report the failed sync and preserve a private handoff outside the repo.

Run backend checks with `(cd server && ../.venv/bin/python -m unittest discover -v)`. Generate the Xcode project from `project.yml` after copying `Local.xcconfig.example` to ignored `Local.xcconfig`. Preserve the one shared voice session for CallKit, iPhone and CarPlay. Do not modify update-managed Hermes core. Obtain any permission still required for external actions; a call is not itself approval.

For Hermes Voice device updates, run `python3 scripts/package_release.py build /path/to/HermesVoice.ipa` and share the verified export. Check that the hosted install manifest targets the iPhone app and that the hosted IPA matches the verified export.


For each feature build, including timers and lights, review the working tree and preserve unrelated edits. Commit and push the shipped source and relevant README and setup documentation to the project remote. Verify local main matches the remote main tip before handback, report the shipped commit hashes and document changes, and list pending local edits separately. Ship each feature in its own verified installable build.
