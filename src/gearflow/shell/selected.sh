#!/usr/bin/env bash
# Non-interactive front end to the existing preparation state machine.
source "$(dirname -- "$0")/main.sh"
PREPARE_ONLY=1
SCRIPT_INVOKED_AS=gearflow
LAYOUT_MIGRATION_SKIPPED=0
# Keep the plan protocol separate from all inherited tool output.
exec 3>&1 1>&2
action="$1"
version="$2"
tag="$3"
if resume_state_exists; then
    load_resume_state
    [[ "$TAG_SCHEME_CHANGE_MODE" != edit ]] || exit 43
    [[ -z "$version" || "$version" == "$RESUME_VERSION" ]] || exit 44
    [[ -z "$tag" || "$tag" == "$RESUME_UPSTREAM_TAG" ]] || exit 44
    if [[ "$action" == plan ]]; then
        printf '%s\0' "$RESUME_PACKAGE" "$RESUME_VERSION" "$RESUME_RELEASE" \
            "$RESUME_UPSTREAM_TAG" "$RESUME_STAGE" "$TAG_SCHEME_NEW_TEMPLATE" >&3
        exit
    fi
else
    rules=.gear/rules
    spec="$(find_spec "$rules" "$(basename "$PWD")")"
    validate_altlinux_layout "$rules" "$spec"
    name="$(trim "$(read_spec_field "$spec" Name)")"
    [[ "$name" =~ ^[A-Za-z0-9][A-Za-z0-9+_.-]*$ ]] || exit 43
    if [[ -z "$version" ]]; then
        version="$(extract_rpm_version_from_tag "$tag" "$rules" "$name")" || exit 45
    fi
    rpm_version_is_valid "$version" || exit 45
    [[ "$RELEASE" =~ ^[A-Za-z0-9][A-Za-z0-9._+~]*$ ]] || exit 43
    resolve_gear_source_tag "$rules" "$name" "$version"
    TAG_SCHEME_CHANGE_MODE=none
    TAG_SCHEME_OLD_TEMPLATE=""
    TAG_SCHEME_NEW_TEMPLATE=""
    if [[ "$tag" != "$RESOLVED_GEAR_SOURCE_TAG" ]]; then
        (( ${#RULE_TEMPLATES[@]} == 1 )) || exit 43
        TAG_SCHEME_CHANGE_MODE=auto
        TAG_SCHEME_OLD_TEMPLATE="${RULE_TEMPLATES[0]}"
        TAG_SCHEME_NEW_TEMPLATE="$(infer_rule_template_from_tag "$tag" "$name" "$version")" || exit 43
    fi
    if [[ "$action" == plan ]]; then
        printf '%s\0' "$name" "$version" "$RELEASE" "$tag" merge "$TAG_SCHEME_NEW_TEMPLATE" >&3
        exit
    fi
    [[ "$(git rev-parse HEAD)" == "$4" && "$(git branch --show-current)" == "$TARGET_BRANCH" ]] || exit 44
    [[ "$(git rev-parse --verify "refs/tags/$tag^{commit}")" == "$5" ]] || exit 44
    initialize_resume_state merge "$name" "$version" "$RELEASE" "$tag"
fi
exec 3>&-
run_saved_update
