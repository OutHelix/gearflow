# shellcheck shell=bash
# SPDX-License-Identifier: MIT

run_saved_update() {
    local rules=.gear/rules spec current_head parent answer tag_commit gitery_only=0 mode rc
    local lease="" branch_oid tag_oid branch_ref tag_ref
    if mode="$(git config --local --bool --get gearflow.gitery-only)"; then
        [[ "$mode" != true ]] || gitery_only=1
    else
        rc=$?
        (( rc == 1 )) || die "Invalid Gitery-only publication setting"
    fi
    if (( gitery_only )) && lease="$(git config --local --get gearflow.publish-lease)"; then
        [[ "$lease" =~ ^([0-9a-f]{40}|[0-9a-f]{64})\ ([0-9a-f]{40}|[0-9a-f]{64})$ ]] \
            || die "Invalid saved publication lease"
        branch_oid="${BASH_REMATCH[1]}"
        tag_oid="${BASH_REMATCH[2]}"
    else
        lease=""
    fi
    if (( ${PREPARE_ONLY:-0} )); then
        case "$RESUME_STAGE" in
            merge|rules|spec|tags|build) ;;
            *) die "The update has already passed preparation; --prepare-only will not run later stages" ;;
        esac
    fi
    TARGET_BRANCH="$RESUME_BRANCH"
    RELEASE="$RESUME_RELEASE"
    [[ "$(git branch --show-current)" == "$TARGET_BRANCH" ]] \
        || die "Resume requires branch '$TARGET_BRANCH'"
    [[ -z "$(git diff --name-only --diff-filter=U)" ]] \
        || die "Resolve and stage the merge conflicts, finish 'git commit --no-edit', then run --resume."
    if git rev-parse -q --verify MERGE_HEAD >/dev/null 2>&1; then
        die "Finish the current merge with 'git commit --no-edit', then run --resume."
    fi
    if [[ -n "$RESUME_UPSTREAM_TAG" ]]; then
        tag_commit="$(git rev-parse --verify "refs/tags/$RESUME_UPSTREAM_TAG^{commit}")" \
            || die "Saved upstream tag is missing: $RESUME_UPSTREAM_TAG"
        [[ "$tag_commit" == "$RESUME_UPSTREAM_COMMIT" ]] || die "Saved upstream tag has moved"
    else
        (( gitery_only )) || die "Saved upstream tag is missing"
        case "$RESUME_STAGE" in commit|tag|push-branch|push-tag|girar|gitery-done) ;; *) die "Invalid standalone publication stage" ;; esac
    fi

    log "Resuming update at stage: $RESUME_STAGE"
    info "Package: $RESUME_PACKAGE $RESUME_VERSION-$RESUME_RELEASE"
    info "Upstream tag: $RESUME_UPSTREAM_TAG"

    while true; do
        current_head="$(git rev-parse HEAD)"
        # Allow only the two expected manual/interrupted commits: the upstream
        # merge and the final packaging commit. Other history changes need review.
        if [[ "$current_head" != "$RESUME_HEAD" ]]; then
            case "$RESUME_STAGE" in
                merge)
                    git merge-base --is-ancestor "$RESUME_HEAD" HEAD && \
                        git merge-base --is-ancestor "$RESUME_UPSTREAM_COMMIT" HEAD \
                        || die "HEAD changed without the expected upstream merge"
                    ;;
                commit)
                    parent="$(git rev-parse HEAD^)"
                    [[ "$parent" == "$RESUME_HEAD" ]] && working_tree_clean_except_backups \
                        || die "HEAD changed unexpectedly before the packaging commit checkpoint"
                    spec="$(find_spec "$rules" "$RESUME_PACKAGE")"
                    check_resume_metadata
                    info "Packaging commit already exists; resuming tag creation."
                    advance_resume_stage tag
                    continue
                    ;;
                *) die "HEAD changed since the saved stage. Saved: $RESUME_HEAD; current: $current_head" ;;
            esac
        fi

        case "$RESUME_STAGE" in
            merge)
                if ! git merge-base --is-ancestor "$RESUME_UPSTREAM_COMMIT" HEAD; then
                    log "Merging upstream tag: $RESUME_UPSTREAM_TAG"
                    if ! git merge --no-edit "refs/tags/$RESUME_UPSTREAM_TAG"; then
                        printf '\nResolve conflicts, stage the resolutions, and finish the merge:\n'
                        printf '  git commit --no-edit\n'
                        printf 'Then resume the saved update:\n  %s --resume %q\n' "$SCRIPT_INVOKED_AS" "$(pwd)"
                        return 1
                    fi
                else
                    info "Upstream tag is already merged."
                fi
                advance_resume_stage rules
                ;;
            rules)
                [[ -f "$rules" ]] || die "$rules disappeared after merge"
                spec="$(find_spec "$rules" "$RESUME_PACKAGE")"
                if (( ! LAYOUT_MIGRATION_SKIPPED )); then
                    validate_altlinux_layout "$rules" "$spec" || return 1
                fi
                resolve_gear_source_tag "$rules" "$(resume_spec_name "$spec")" "$RESUME_VERSION"
                if [[ "$RESOLVED_GEAR_SOURCE_TAG" != "$RESUME_UPSTREAM_TAG" ]]; then
                    apply_planned_tag_scheme_change "$rules" "$(resume_spec_name "$spec")" \
                        "$RESUME_VERSION" "$RESUME_UPSTREAM_TAG"
                else
                    info "Gear rules already refer to the selected source tag."
                fi
                advance_resume_stage spec
                ;;
            spec)
                spec="$(find_spec "$rules" "$RESUME_PACKAGE")"
                if (( ! LAYOUT_MIGRATION_SKIPPED )); then
                    validate_altlinux_layout "$rules" "$spec" || return 1
                fi
                if resume_spec_update_is_applied "$spec"; then
                    info "Spec and release changelog entry are already updated."
                else
                    need_cmd add_changelog
                    log "Updating spec and changelog"
                    update_spec "$spec" "$RESUME_VERSION"
                fi
                advance_resume_stage tags
                ;;
            tags)
                spec="$(find_spec "$rules" "$RESUME_PACKAGE")"
                check_resume_spec "$spec"
                resolve_gear_source_tag "$rules" "$(resume_spec_name "$spec")" "$RESUME_VERSION"
                [[ "$RESOLVED_GEAR_SOURCE_TAG" == "$RESUME_UPSTREAM_TAG" ]] \
                    || die "Gear rules do not match the saved upstream tag"
                need_cmd gear-store-tags
                log "Updating stored gear tags"
                gear-store-tags -acv
                advance_resume_stage build
                ;;
            build)
                check_resume_metadata
                spec="$(find_spec "$rules" "$RESUME_PACKAGE")"
                if ! spec_has_release_changelog "$spec" "$RESUME_VERSION"; then
                    need_cmd add_changelog
                    log "Restoring the release changelog entry"
                    update_spec "$spec" "$RESUME_VERSION"
                fi
                if (( ${PREPARE_ONLY:-0} )); then
                    info "Preparation complete. Changes are uncommitted; progress is saved before build."
                    info "Review changes, stage package files, then run: gearflow build"
                    return 0
                fi
                need_cmd gear
                need_cmd hsh
                if ! run_test_build; then
                    printf '\nChanges and progress are preserved. Fix the package, then run:\n'
                    printf '  %s --resume %q\n' "$SCRIPT_INVOKED_AS" "$(pwd)"
                    return 1
                fi
                advance_resume_stage commit
                ;;
            commit)
                check_resume_metadata
                need_cmd gear-commit
                spec="$(find_spec "$rules" "$RESUME_PACKAGE")"
                check_resume_spec "$spec"
                git diff-index --cached --quiet HEAD -- \
                    && die "No staged packaging changes to commit"
                log "Creating gear commit"
                gear-commit --no-edit
                advance_resume_stage tag
                ;;
            tag)
                RESUME_GEAR_TAG="$RESUME_VERSION-$RESUME_RELEASE"
                if [[ -n "$lease" ]]; then
                    need_cmd gear-create-tag
                    log "Creating or replacing signed gear tag: $RESUME_GEAR_TAG"
                    gear-create-tag --force
                elif ! git show-ref --verify --quiet "refs/tags/$RESUME_GEAR_TAG"; then
                    need_cmd gear-create-tag
                    log "Creating signed gear tag"
                    gear-create-tag
                fi
                [[ "$(git rev-parse --verify "refs/tags/$RESUME_GEAR_TAG^{commit}")" == "$RESUME_HEAD" ]] \
                    || die "Expected gear tag '$RESUME_GEAR_TAG' does not point to the packaging commit"
                [[ "$(git cat-file -t "refs/tags/$RESUME_GEAR_TAG")" == tag ]] \
                    || die "Gear tag must be an annotated signed tag"
                git cat-file tag "refs/tags/$RESUME_GEAR_TAG" | \
                    grep -Eq '^-----BEGIN (PGP SIGNATURE|SSH SIGNATURE|SIGNED MESSAGE)-----$' \
                    || die "Gear tag has no signature"
                advance_resume_stage push-branch
                ;;
            push-branch|push-tag)
                working_tree_clean_except_backups || die "Uncommitted changes appeared after gear-commit"
                [[ "$(git rev-parse --verify "refs/tags/$RESUME_GEAR_TAG^{commit}")" == "$RESUME_HEAD" ]] \
                    || die "Saved gear tag has moved"
                need_cmd ssh
                ensure_gitery_repo "$RESUME_PACKAGE"
                if git remote get-url origin >/dev/null 2>&1; then
                    git remote set-url origin "gitery:packages/$RESUME_PACKAGE"
                else
                    git remote add origin "gitery:packages/$RESUME_PACKAGE"
                fi
                branch_ref="refs/heads/$TARGET_BRANCH"
                tag_ref="refs/tags/$RESUME_GEAR_TAG"
                if [[ -n "$lease" ]]; then
                    log "Replacing branch and tag with their saved leases"
                    git push --atomic -u --no-follow-tags \
                        --force-with-lease="$branch_ref:$branch_oid" \
                        --force-with-lease="$tag_ref:$tag_oid" origin \
                        "$branch_ref:$branch_ref" "$tag_ref:$tag_ref"
                    advance_resume_stage girar
                    continue
                fi
                if [[ "$RESUME_STAGE" == push-branch ]]; then
                    log "Pushing branch: $TARGET_BRANCH"
                    if (( gitery_only )); then
                        git push --dry-run --no-follow-tags origin "$tag_ref:$tag_ref"
                        git push -u --no-follow-tags origin "$branch_ref:$branch_ref"
                    else
                        git push -u origin "$TARGET_BRANCH"
                    fi
                    advance_resume_stage push-tag
                else
                    log "Pushing gear tag: $RESUME_GEAR_TAG"
                    if (( gitery_only )); then
                        git push --no-follow-tags origin "$tag_ref:$tag_ref"
                    else
                        git push origin "$RESUME_GEAR_TAG"
                    fi
                    advance_resume_stage girar
                fi
                ;;
            girar)
                if (( gitery_only )) || [[ -t 0 && -t 1 ]]; then
                    if (( ! gitery_only )); then
                        info "Published to Gitery. To submit separately: gearflow task submit --test-only ."
                    fi
                    advance_resume_stage gitery-done
                    continue
                fi
                need_cmd ssh
                # SSH may submit a task and lose its response. Save this marker
                # BEFORE submission so a retry never silently creates a duplicate.
                advance_resume_stage girar-pending
                handle_girar "$RESUME_PACKAGE" "$RESUME_GEAR_TAG"
                advance_resume_stage done
                ;;
            girar-pending)
                warn "The previous Girar step was interrupted; its submission result is unknown."
                info "To reuse an empty task, choose retry, answer no to standalone and enter its task number."
                info "For an existing task with unfinished rebuilds, use task rebuild TASK first."
                while true; do
                    read -r -p "Check Girar, then choose: [d]already submitted, [r]retry submission, [q]uit: " answer
                    case "${answer,,}" in
                        d|done) advance_resume_stage done; break ;;
                        r|retry) advance_resume_stage girar; break ;;
                        q|quit|"") return 1 ;;
                        *) printf 'Please choose d, r or q.\n' ;;
                    esac
                done
                ;;
            done|gitery-done)
                printf '\nDone.\nPackage: %s\nVersion: %s\nTag:     %s\n' \
                    "$RESUME_PACKAGE" "$RESUME_VERSION" "$RESUME_GEAR_TAG"
                git config --local --replace-all gear-update-upstream.last-update \
                    "$(git config --local --get gear-update-upstream.resume)"
                remove_resume_state
                return 0
                ;;
        esac
    done
}

resume_spec_name() {
    local name
    name="$(trim "$(read_spec_field "$1" Name || true)")"
    [[ -n "$name" && "$name" != *'%'* ]] || name="$RESUME_PACKAGE"
    printf '%s\n' "$name"
}

resume_update() {
    open_resume_repository "${1:-.}"
    load_resume_state
    save_resume_state
    run_saved_update
}

# Bootstrap progress for a merge performed manually or with an older script.
resume_after_merge() {
    local package rules=.gear/rules spec spec_name tag version detected release stage answer
    open_resume_repository "${1:-.}"
    ! resume_state_exists || die "Saved progress exists; use --resume instead"
    [[ "$(git branch --show-current)" == "$TARGET_BRANCH" ]] || die "Use branch '$TARGET_BRANCH'"
    [[ -z "$(git diff --name-only --diff-filter=U)" ]] || die "Resolve the merge conflicts first"
    if git rev-parse -q --verify MERGE_HEAD >/dev/null 2>&1; then
        die "Finish the merge with 'git commit --no-edit' first"
    fi
    package="$(basename "$(pwd)")"
    spec="$(find_spec "$rules" "$package")"
    spec_name="$(resume_spec_name_for_package "$spec" "$package")"
    printf '\nLast commit:\n'
    git --no-pager log -1 --format='%h %s'
    while true; do
        read -r -p "Already merged upstream tag (exact local tag name): " tag
        tag="$(trim "$tag")"
        if git rev-parse --verify "refs/tags/$tag^{commit}" >/dev/null 2>&1 && \
            git merge-base --is-ancestor "refs/tags/$tag^{commit}" HEAD; then
            break
        fi
        printf 'That local tag is missing or has not been merged into HEAD.\n'
    done
    detected="$(extract_rpm_version_from_tag "$tag" "$rules" "$spec_name" || true)"
    while true; do
        read -r -p "New package Version [${detected:-enter explicitly}]: " version
        version="$(trim "${version:-$detected}")"
        rpm_version_is_valid "$version" && break
        printf 'Enter a valid RPM Version.\n'
    done
    if [[ "$(trim "$(read_spec_field "$spec" Version)")" == "$version" ]]; then
        release="$(trim "$(read_spec_field "$spec" Release)")"
    else
        release="$RELEASE"
    fi
    [[ -n "$release" && "$release" != *'%'* ]] || die "Cannot determine Release"
    LAYOUT_MIGRATION_SKIPPED=0
    if ! validate_altlinux_layout "$rules" "$spec"; then
        ask_yes_no "Skip the layout check for this update" || return 1
        LAYOUT_MIGRATION_SKIPPED=1
    fi
    resolve_gear_source_tag "$rules" "$spec_name" "$version"
    plan_tag_scheme_change "$rules" "$spec_name" "$version" "$tag"
    printf '\nChoose the NEXT step that still needs to run:\n'
    printf '  r: update source tag in rules, then spec/changelog, tags and build\n'
    printf '  s: rules already updated; update spec/changelog, tags and build\n'
    printf '  t: rules and spec/changelog already updated; refresh tags and build\n'
    printf '  b: all metadata already updated; rerun build and finalize\n'
    while true; do
        read -r -p "Next step [r/s/t/b, default r; q to quit]: " answer
        case "${answer,,}" in
            r|rules|"") stage=rules; break ;;
            s|spec) stage=spec; break ;;
            t|tags) stage=tags; break ;;
            b|build) stage=build; break ;;
            q|quit) return 1 ;;
            *) printf 'Please choose r, s, t, b or q.\n' ;;
        esac
    done
    initialize_resume_state "$stage" "$package" "$version" "$release" "$tag"
    run_saved_update
}

resume_spec_name_for_package() {
    local RESUME_PACKAGE="$2"
    resume_spec_name "$1"
}
