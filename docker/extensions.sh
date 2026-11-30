#!/bin/bash
# TT-Channelmaster — unpack the config's extension files in the container
# Sourced by docker/entrypoint.sh. Not run directly.
#
# On k3s, deploy/k8s.sh ships only the resolved channelmaster.yaml as the
# config, plus the files the roles list under skills, plugins and mcp_servers
# packed in one archive, as an optional ConfigMap. Docker bind-mounts the whole
# config folder instead and has no such mount, so there is nothing to do there.

# Must match EXTENSIONS_ARCHIVE_NAME in channelmaster/extension_bundle.py,
# which packs it.
EXTENSIONS_ARCHIVE_NAME="extensions.tar.gz"

# Extract <mount_dir>/extensions.tar.gz into <config_root>, where the config
# loader resolves the roles' relative paths. Does nothing when the mount folder
# or the archive is absent (the ConfigMap is optional and mounts as an empty
# folder when the config has no extensions).
#
# Never deletes anything under <config_root>: on docker that folder is the
# user's own, bind-mounted from the host. On k3s it is part of the container
# filesystem, new with every pod, so no file of an earlier deploy can be there.
unpack_config_extensions() {
    local mount_dir=$1 config_root=$2
    local archive="${mount_dir}/${EXTENSIONS_ARCHIVE_NAME}"

    [ -f "$archive" ] || return 0

    tar -xzf "$archive" -C "$config_root"

    # Root unpacks, and as root tar restores the modes the files had on the
    # deploying host, where they may be private to the user. The agents run as
    # user claude and only read these files, as they would from docker's
    # read-only config mount. The top-level names are what the archive added:
    # on k3s the config root otherwise holds only channelmaster.yaml.
    local top_level_names name
    top_level_names=$(tar -tzf "$archive" | cut -d/ -f1 | sort -u)
    while IFS= read -r name; do
        [ -n "$name" ] || continue
        # The packer stores no links, but an archive from elsewhere may: chmod
        # follows a link named here, so root would change the target's mode
        # (outside the config root) or fail on a dangling one. Links met
        # inside the recursion are left alone by chmod itself.
        [ -L "${config_root}/${name}" ] && continue
        chmod -R a+rX "${config_root}/${name}"
    done <<< "$top_level_names"

    echo "[entrypoint] Extensions: unpacked into ${config_root}"
}
