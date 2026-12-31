# Changelog

## 0.1.6 — 2026-12-31

- Publish successful builds of existing legacy Gear packages when the package
  name, spec location and Gear rules are preserved.
- Preview a staged build with `gearflow ml preflight`, including profile and
  builder checks, without launching or reserving hasher.
- Add opt-in `ml build --delta` for repeated failures, Maven dependency
  changes and unpackaged files. Keep complete diagnostics in saved runs.
- Shorten the ALT packaging skill and document the retry workflow.

## 0.1.5 — 2026-12-30

- Report additional missing Maven artifacts, including optional dependencies,
  parent and import POMs, and annotation processors. Avoid stale matches when
  comparing failure details across attempts.
- Add `--brief` to `gearflow ml status`, `build` and `diagnose`. Summarize
  Maven Surefire failures by test site without changing saved build records,
  hasher selection or exit codes.
- Streamline local package rebuilds and repeated diagnostics in the
  alt-package-update skill while preserving branch-specific repositories.

## 0.1.4 — 2026-12-30

- Reuse a compatible hasher environment when switching between an explicit
  target and the same default profile, in either direction.
- Compare the contents of the hasher configuration, APT profile, source
  list and source fragments. Touching those files no longer forces hsh.
- Run repository tests in temporary home directories independent of the
  user's hasher configuration.

## 0.1.3 — 2026-12-30

- Keep local RPMs and SRPMs in separate repositories for each ALT branch
  while sharing one hasher workdir. Sisyphus keeps the existing repository.
  Rebuild local dependencies for other branches once with the same target.
- Show the saved target in runs, diagnose and explain. Use --target p11
  to filter history or select the latest p11 attempt in both CLI and ML.
- Find test failures and compiler errors beyond the last 120 log lines.
  Show the cause and failing test count when available.

## 0.1.2 — 2026-12-30

- Run `gearflow build --target p11` or `gearflow ml build --target p11`
  to select `~/.hasher/apt.conf.p11` for one build. The Git branch, spec
  and global hasher configuration stay unchanged.
- Check the selected APT sources and start a fresh hasher build when the
  target or sources change. Compatible retries can use hsh-rebuild.
- Keep the selected target in retry commands and include it in JSON results.

## 0.1.1 — 2026-12-27

- Report unresolved Maven dependencies, Java compiler locations and failing
  %check commands. Distinguish a failed builder from an unknown outcome.
- Explain full hasher builds and allow compatible retries after Maven errors.
  Track continued BuildRequires lines when checking the environment.
- Compare the last build with the index and tracked files separately.
  Use `ml build --guard-unstaged` to avoid repeating an outdated index.
- Add `ml runs` and `ml diagnose RUN`, and show relevant log context first
  in `explain`.
- List spec sections, select fields and subpackages, and keep short
  replacements together in paged diffs.
- Allow empty .git placeholders above external paths while protecting
  repositories and linked worktrees.

## 0.1.0 — 2026-12-27

- Inspect package status and build the staged snapshot with automatic log
  paths and hasher mode selection. Follow the latest log with `log -f`.
- Diagnose failed builds and block publication of unpackaged files.
- Add `gearflow ml` with versioned JSON responses for CLI agents.
- Resume update preparation and Gitery publication, and submit multiple
  packages to one Girar task in the requested order.
- Show task checks and architectures more accurately. Filter failures with
  `--failed`, use `--compact` for one line per task and stop watching with
  `--until-finished`.
- Add Bash and fish completions.

## 0.0.9 — 2026-12-21

- Add `build --tee` to show build output while saving it to the log.

## 0.0.8 — 2026-12-15

- Create and verify the spec changelog entry before building an upstream update.
  Resume repairs a missing entry for the selected release.
- Use `Updated to <version>.` for new spec changelog entries.

## 0.0.7 — 2026-12-15

- Preview upstream tags, versions and gear rules with `update --plan`.
- Keep prepared progress after a technical commit with `update --accept-head`.
- Repeat a local build with `build --rebuild` and the same log behavior.
- Make Gitery publication non-forcing by default. Replace a published release
  explicitly with leases for both remote refs.
- Add `task run --message` and keep Girar rebuild submission separate from task execution.
- Show additional task architectures, hide major-only updates on request, and
  improve terminal redraws and upstream tag detection.

## 0.0.6 — 2026-11-25

- Build the selected package, initialize hasher once, and build dependencies
  with `hsh`. Save preparation progress.
- Add `rebuild --clear` to remove local rebuild directories after confirmation.
- Keep individual failure logs beside `rebuild.log`.
- Fall back to the SRPM import repository when a rebuild tag cannot be cloned
  from the gear repository.
- Align rebuild log columns and show the status before the package and version.

## 0.0.5 — 2026-11-25

- Move Girar reverse dependency planning and submission to `task rebuild`.
- Add local `rebuild` to clone and build reverse dependencies in RDB order
  with hasher, with optional filtering of existing Beehive failures.
- Save the rebuild queue and log each package as `BUILDING`, `DONE` or
  `FAILED`. Resume retries the interrupted package.
- Shorten the README command and option reference.

## 0.0.4 — 2026-11-23

- Include migrated packaging files in the layout commit even when their new paths
  match Git ignore rules. Report staging and commit failures immediately.
- Honor `update DIR` after a layout migration commit when the release tag still
  points to an earlier commit.
- Reuse an existing `gear-commit` during Gitery-only publication, recreate the
  signed release tag, and force-push the package branch and tag to Gitery.

## 0.0.2 — 2026-11-05

- Add `build DIR --log FILE`: quiet hasher builds of prepared trees with exact
  build exit status, including initial builds and retries.
- Add `update --prepare-only`: stop after preparing metadata and stored tags.
- Add `publish DIR --gitery-only`: commit, sign and push independently of builds
  and Girar, retaining progress and publication intent across interrupted pushes.
- Exclude registered build logs and editor backups from staging and publication.
- Forward build interruption signals to the builder process group.

## 0.0.1 — 2026-11-05

First gearflow release, combining repokeep monitoring and package update workflows.

- Check upstream GitHub releases and OSV advisories for ALT Linux packages.
- View Girar tasks, architectures, sources and approvals, with watch and JSON output.
- Prepare packaging layouts, update source tags/spec/changelog, build with hasher
  and submit packages and reverse dependency rebuilds to Girar.
- Resume interrupted updates using existing Git config checkpoints.
- Provide validated CLI arguments, command-specific help and installable wheel/sdist.
- Remove the standalone `gear-update-upstream` launcher; use `gearflow update`.

The historical `repokeep/v*` tags refer to repokeep releases, not gearflow versions.
