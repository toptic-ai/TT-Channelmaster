"""Pack the extension files a config's roles reference into one archive.

On docker the whole config folder is mounted into the container, so the
skills, plugins and MCP scripts the roles name are simply there. On k3s only
channelmaster.yaml travels in a ConfigMap. The deploy runs this module to
collect every referenced file into a gzip tar that ships as a second
ConfigMap and is unpacked under the config folder in the pod.

The docker deploy runs it with --check, which only collects the referenced
paths: the listed ones must exist and stay inside the folder. It writes
nothing. Docker mounts the folder as it is, so the rules for links, special
files and size apply only when the archive is built for k3s.

Usage: python3 -m channelmaster.extension_bundle <config_dir> <archive_path>
       python3 -m channelmaster.extension_bundle --check <config_dir>
"""

from __future__ import annotations

import argparse
import gzip
import os
import stat
import sys
import tarfile

import yaml

from channelmaster.config_paths import MCP_DIR_NAME, ConfigPathError, inside_config_dir, mcp_arg_path


EXTENSIONS_ARCHIVE_NAME = 'extensions.tar.gz'
# Size limit for an object's annotations, all keys and values together
# (TotalAnnotationSizeLimitB in k8s.io/apimachinery/pkg/api/validation/objectmeta.go).
# deploy/k8s.sh applies client-side, and client-side `kubectl apply` copies the
# whole ConfigMap into the kubectl.kubernetes.io/last-applied-configuration
# annotation, so this limit binds long before the 1 MiB a ConfigMap may hold.
ANNOTATION_MAX_BYTES = 256 * 1024
# Room in that annotation for everything but the archive: the annotation key,
# the ConfigMap's name, namespace, labels, data key and JSON punctuation.
# Measured at 369 bytes with a 63-character profile, the longest a label value
# allows, so this leaves ample margin.
MANIFEST_ALLOWANCE_BYTES = 4 * 1024
# The archive sits in `binaryData`, base64-encoded: every 3 bytes become 4.
_BASE64_INPUT_BLOCK = 3
_BASE64_OUTPUT_BLOCK = 4
# kustomize writes that base64 as a YAML block in lines of this many characters
# (seen in `kubectl kustomize` output of kustomize v5.7.1, kubectl v1.34).
# `kubectl apply -k` parses that YAML, so the value keeps a newline per line,
# and the annotation holds it as JSON, where each newline is the two-byte
# escape `\n`. This follows the kustomize/kubectl code path; it has not been
# observed on an API server.
_KUSTOMIZE_BASE64_LINE_LENGTH = 70
_JSON_ESCAPED_NEWLINE_BYTES = 2
# Annotation bytes one full line of base64 costs, its escaped newline included.
_ANNOTATION_BYTES_PER_BASE64_LINE = _KUSTOMIZE_BASE64_LINE_LENGTH + _JSON_ESCAPED_NEWLINE_BYTES
# Whole lines of base64 that fit next to the rest of the manifest.
_MAX_BASE64_LINES = (ANNOTATION_MAX_BYTES - MANIFEST_ALLOWANCE_BYTES) // _ANNOTATION_BYTES_PER_BASE64_LINE
# Largest archive whose ConfigMap still passes client-side `kubectl apply`:
# whole base64 blocks only, so its encoding never runs past those lines.
CONFIGMAP_MAX_BYTES = (_MAX_BASE64_LINES * _KUSTOMIZE_BASE64_LINE_LENGTH // _BASE64_OUTPUT_BLOCK) * _BASE64_INPUT_BLOCK
CONFIG_FILE_NAME = 'channelmaster.yaml'

# Role fields whose entries are paths that must exist in the config folder.
_REQUIRED_PATH_FIELDS = ('skills', 'plugins')
# Members carry this mtime, no owner and fixed modes, so the same tree packs to
# the same bytes whatever the deploying host's umask, and `kubectl apply` sees
# no change between deploys. Root recreates the modes in the pod, so setuid,
# setgid and sticky bits are never stored.
_ARCHIVE_MTIME = 0
_ARCHIVE_UID = 0
_ARCHIVE_GID = 0
_ARCHIVE_FILE_MODE = 0o644
_ARCHIVE_EXECUTABLE_MODE = 0o755
_ARCHIVE_DIR_MODE = 0o755
_ANY_EXECUTE_BIT = stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
# Python writes these when a server script runs on the host; they would change
# the archive bytes on every such run and are rebuilt in the pod anyway.
_SKIPPED_DIR_NAME = '__pycache__'
_EXIT_OK = 0
_EXIT_ERROR = 1


class ExtensionBundleError(Exception):
    """A referenced extension file is missing or outside the config folder, the
    config is wrongly shaped, the tree holds a link that dangles or leads
    outside or a file that is neither regular nor a folder, or the archive is
    too large to ship."""


def _role_paths(role_name: str, role, config_dir: str) -> set[str]:
    # The shape is checked here because the packer runs before the config
    # loader ever sees the file: a scalar would otherwise be iterated character
    # by character, a list would end in a traceback instead of an error line.
    if not isinstance(role, dict):
        raise ExtensionBundleError(f"role '{role_name}' must be a mapping of fields, got {type(role).__name__}")
    paths = set()
    for field in _REQUIRED_PATH_FIELDS:
        entries = role.get(field)
        if entries is None:
            continue
        if not isinstance(entries, list):
            raise ExtensionBundleError(
                f"role '{role_name}': {field} must be a list of paths, got {type(entries).__name__}"
            )
        for entry in entries:
            if not isinstance(entry, str):
                raise ExtensionBundleError(
                    f"role '{role_name}': {field} entries must be string paths, got {type(entry).__name__}"
                )
            # Absolute paths point into the image, not the config folder.
            if os.path.isabs(entry):
                continue
            normalized = inside_config_dir(entry)
            # Docker mounts only the config folder, so a path outside it
            # cannot work there either; refuse it here instead of shipping
            # something that only k3s would see.
            if normalized is None:
                raise ExtensionBundleError(
                    f"role '{role_name}': {field} path '{entry}' is not inside the config folder {config_dir}"
                )
            if not os.path.exists(os.path.join(config_dir, normalized)):
                raise ExtensionBundleError(
                    f"role '{role_name}': {field} path '{entry}' not found in the config folder {config_dir}"
                )
            paths.add(normalized)

    mcp_servers = role.get('mcp_servers')
    if mcp_servers is None:
        mcp_servers = {}
    elif not isinstance(mcp_servers, dict):
        raise ExtensionBundleError(
            f"role '{role_name}': mcp_servers must be a mapping of server names to specs, "
            f"got {type(mcp_servers).__name__}"
        )
    # The config loader resolves MCP args by the same rule, so what it makes
    # absolute in the pod is exactly what ships here.
    for server_name, spec in mcp_servers.items():
        if not isinstance(spec, dict) or not isinstance(spec.get('args'), list):
            continue
        for arg in spec['args']:
            try:
                normalized = mcp_arg_path(arg, config_dir)
            except ConfigPathError as e:
                raise ExtensionBundleError(f"role '{role_name}': mcp_servers.{server_name} arg '{arg}' {e}") from e
            if normalized is not None:
                paths.add(normalized)
    return paths


def _drop_covered(paths: set[str]) -> list[str]:
    """Sorted paths without those inside another listed folder: tar adds
    folders recursively, so a covered path would be packed twice."""
    # Compare with every kept folder, not just the last one: 'mcp-tools'
    # sorts between 'mcp' and 'mcp/deploy.py'.
    kept = []
    for path in sorted(paths):
        if any(path.startswith(folder + os.sep) for folder in kept):
            continue
        kept.append(path)
    return kept


def collect_extension_paths(config: dict, config_dir: str) -> list[str]:
    """Paths relative to config_dir of every file or folder the roles' skills,
    plugins and MCP server args reference, plus the mcp/ folder if present.

    Raises ExtensionBundleError naming the role and the path when a skill or
    plugin is missing or lies outside the config folder, or when an MCP arg
    breaks the rules of config_paths.mcp_arg_path; and naming the role and the
    field when the config is wrongly shaped. The config file itself is never
    collected.
    """
    if not isinstance(config, dict):
        raise ExtensionBundleError(f"{CONFIG_FILE_NAME} must hold a mapping, got {type(config).__name__}")
    roles = config.get('roles')
    if roles is None:
        roles = {}
    elif not isinstance(roles, dict):
        raise ExtensionBundleError(f"roles must be a mapping of role names to roles, got {type(roles).__name__}")
    paths = set()
    for role_name, role in roles.items():
        paths |= _role_paths(role_name, role, config_dir)
    # The pod already has channelmaster.yaml through its own mount, and
    # unpacking a copy would make the entrypoint's tar try to overwrite that
    # read-only file and stop the container.
    paths.discard(CONFIG_FILE_NAME)
    if os.path.isdir(os.path.join(config_dir, MCP_DIR_NAME)):
        paths.add(MCP_DIR_NAME)
    return _drop_covered(paths)


def _is_skipped_dir(path: str) -> bool:
    return os.path.basename(path) == _SKIPPED_DIR_NAME and os.path.isdir(path)


def _check_tree(config_dir: str, relative: str) -> None:
    """Raise ExtensionBundleError unless every path at or below relative is a
    regular file or folder inside the config folder once links are followed.

    The archive stores what links point to, never the links: a link packed as
    a link would dangle in the pod. A target outside the config folder is
    refused for the same reason as a `../` path. Named pipes, sockets and
    device nodes are refused because root would recreate them in the pod."""
    config_root = os.path.realpath(config_dir)

    def visit(relative_path: str, folders_above: frozenset[str]) -> None:
        path = os.path.join(config_dir, relative_path)
        real = os.path.realpath(path)
        if os.path.islink(path) and not os.path.exists(real):
            raise ExtensionBundleError(
                f"extension path '{relative_path}' is a symlink to '{os.readlink(path)}', which does not exist"
            )
        # Also catches a listed path below a linked folder, which is no link itself.
        if not real.startswith(config_root + os.sep):
            raise ExtensionBundleError(
                f"extension path '{relative_path}' links to '{real}', which is not inside the config folder "
                f"{config_dir}"
            )
        if os.path.isdir(path):
            # Packing the content of a link to a folder that holds it would never end.
            if real in folders_above:
                raise ExtensionBundleError(
                    f"extension path '{relative_path}' is a symlink to a folder that holds it ('{real}')"
                )
            for name in sorted(os.listdir(path)):
                if _is_skipped_dir(os.path.join(path, name)):
                    continue
                visit(os.path.join(relative_path, name), folders_above | {real})
        # isfile follows links, so a link to a pipe is refused as well.
        elif not os.path.isfile(path):
            raise ExtensionBundleError(
                f"extension path '{relative_path}' is not a regular file or folder (a named pipe, socket or "
                f"device), which cannot be shipped"
            )

    visit(relative, frozenset())


def _normalize_member(member: tarfile.TarInfo) -> tarfile.TarInfo | None:
    """The member as it is stored, or None to leave it out (with its content,
    for a folder)."""
    if member.isdir() and os.path.basename(member.name) == _SKIPPED_DIR_NAME:
        return None
    member.uid = _ARCHIVE_UID
    member.gid = _ARCHIVE_GID
    member.uname = ''
    member.gname = ''
    member.mtime = _ARCHIVE_MTIME
    if member.isdir():
        member.mode = _ARCHIVE_DIR_MODE
    elif member.mode & _ANY_EXECUTE_BIT:
        member.mode = _ARCHIVE_EXECUTABLE_MODE
    else:
        member.mode = _ARCHIVE_FILE_MODE
    return member


def build_bundle(config_dir: str, relative_paths: list[str], archive_path: str) -> int:
    """Write a gzip tar of relative_paths (member names as given) and return
    its size in bytes. When the list is empty, returns 0 and leaves no file at
    archive_path, removing one an earlier run left there.

    Symlinks are packed as the content they point to, `__pycache__` folders
    are left out. Raises ExtensionBundleError, leaving no file behind, when a
    symlink dangles or points outside the config folder, when the tree holds a
    file that is neither regular nor a folder, and when the archive is over
    CONFIGMAP_MAX_BYTES, so the deploy stops before `kubectl apply` does.
    """
    if not relative_paths:
        if os.path.lexists(archive_path):
            os.remove(archive_path)
        return 0
    for relative in relative_paths:
        _check_tree(config_dir, relative)
    try:
        with open(archive_path, 'wb') as raw:
            # tarfile's own 'w:gz' writes the file name and the current time
            # into the gzip header, which would change the bytes every run.
            with gzip.GzipFile(filename='', mode='wb', fileobj=raw, mtime=_ARCHIVE_MTIME) as compressed:
                # dereference: store what links point to (checked above), and
                # no hard-link members either. With the special files refused
                # above, only regular files and folders remain.
                with tarfile.open(fileobj=compressed, mode='w', dereference=True) as tar:
                    for relative in relative_paths:
                        tar.add(os.path.join(config_dir, relative),
                                arcname=relative,
                                filter=_normalize_member)
    except BaseException:
        if os.path.exists(archive_path):
            os.remove(archive_path)
        raise

    size = os.path.getsize(archive_path)
    if size > CONFIGMAP_MAX_BYTES:
        os.remove(archive_path)
        raise ExtensionBundleError(
            f"extension archive is {size} bytes, over the limit of {CONFIGMAP_MAX_BYTES} bytes "
            f"for an archive whose ConfigMap still passes client-side `kubectl apply` (the "
            f"last-applied-configuration annotation carries it base64-encoded and holds at most "
            f"{ANNOTATION_MAX_BYTES} bytes)"
        )
    return size


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog='python3 -m channelmaster.extension_bundle',
                                     description="Pack a config's extension files for the k3s deploy, "
                                                 "or only check the listed paths (--check)")
    parser.add_argument('config_dir', help=f'folder holding {CONFIG_FILE_NAME}')
    parser.add_argument('archive_path',
                        nargs='?',
                        help='archive to write; not created when there is nothing to pack')
    parser.add_argument('--check',
                        action='store_true',
                        help='only check that the listed paths exist and stay inside the config folder, as for '
                             'docker, which mounts the folder; write nothing')
    args = parser.parse_args(argv)
    if args.check and args.archive_path is not None:
        parser.error('--check takes no archive_path')
    if not args.check and args.archive_path is None:
        parser.error('archive_path is required unless --check is given')

    try:
        with open(os.path.join(args.config_dir, CONFIG_FILE_NAME)) as f:
            config = yaml.safe_load(f) or {}
        paths = collect_extension_paths(config, args.config_dir)
        if not args.check:
            build_bundle(args.config_dir, paths, args.archive_path)
    except (ExtensionBundleError, OSError, yaml.YAMLError) as e:
        print(f"error: {e}", file=sys.stderr)
        return _EXIT_ERROR
    return _EXIT_OK


if __name__ == '__main__':
    sys.exit(main())
