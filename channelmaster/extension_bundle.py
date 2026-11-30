"""Pack the extension files a config's roles reference into one archive.

On docker the whole config folder is mounted into the container, so the
skills, plugins and MCP scripts the roles name are simply there. On k3s only
channelmaster.yaml travels in a ConfigMap. The deploy runs this module to
collect every referenced file into a gzip tar that ships as a second
ConfigMap and is unpacked under the config folder in the pod. The docker
deploy runs it too, with --no-size-limit and into a scratch file, only to stop
on a missing or unservable file before the container starts.

Usage: python3 -m channelmaster.extension_bundle [--no-size-limit] <config_dir> <archive_path>
"""

import argparse
import gzip
import os
import sys
import tarfile

import yaml


EXTENSIONS_ARCHIVE_NAME = 'extensions.tar.gz'
# Folder in the config that holds MCP server scripts. It is shipped whole,
# whether or not a role names it, so helper modules a script imports arrive too.
MCP_DIR_NAME = 'mcp'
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
# Members carry this mtime and no owner, so the same tree packs to the same
# bytes and `kubectl apply` sees no change between deploys.
_ARCHIVE_MTIME = 0
_ARCHIVE_UID = 0
_ARCHIVE_GID = 0
_EXIT_OK = 0
_EXIT_ERROR = 1


class ExtensionBundleError(Exception):
    """A referenced extension file is missing or outside the config folder,
    a symlink in it dangles or leads outside, or the archive is too large to ship."""


def inside_config_dir(path: str) -> str | None:
    """The normalized form of a relative path if it names something below the
    config folder, else None. The folder itself does not count: shipping it
    would pack the whole config.

    This is the single rule for what counts as a config-folder path. Both the
    config loader (which makes such MCP args absolute) and this bundle (which
    ships them to k3s) use it, so every path the loader resolves is one the
    pod receives."""
    normalized = os.path.normpath(path)
    if normalized == os.curdir or normalized == os.pardir or normalized.startswith(os.pardir + os.sep):
        return None
    return normalized


def _role_paths(role_name: str, role: dict, config_dir: str) -> set[str]:
    paths = set()
    for field in _REQUIRED_PATH_FIELDS:
        for entry in role.get(field) or []:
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

    # An MCP arg is only a path when it names something in the config folder;
    # anything else (`--flag`, `/opt/...`, a port) is an ordinary argument.
    for spec in (role.get('mcp_servers') or {}).values():
        if not isinstance(spec, dict) or not isinstance(spec.get('args'), list):
            continue
        for arg in spec['args']:
            if not isinstance(arg, str) or os.path.isabs(arg):
                continue
            normalized = inside_config_dir(arg)
            if normalized is not None and os.path.exists(os.path.join(config_dir, normalized)):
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
    plugin is missing or lies outside the config folder. The config file itself
    is never collected.
    """
    paths = set()
    for role_name, role in (config.get('roles') or {}).items():
        paths |= _role_paths(role_name, role or {}, config_dir)
    # The pod already has channelmaster.yaml through its own mount, and
    # unpacking a copy would make the entrypoint's tar try to overwrite that
    # read-only file and stop the container.
    paths.discard(CONFIG_FILE_NAME)
    if os.path.isdir(os.path.join(config_dir, MCP_DIR_NAME)):
        paths.add(MCP_DIR_NAME)
    return _drop_covered(paths)


def _check_links(config_dir: str, relative: str) -> None:
    """Raise ExtensionBundleError unless every path at or below relative is
    real content inside the config folder once links are followed.

    The archive stores what links point to, never the links: a link packed as
    a link would dangle in the pod. A target outside the config folder is
    refused for the same reason as a `../` path: docker mounts only that folder
    and could not serve it either."""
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
        if not os.path.isdir(path):
            return
        # Packing the content of a link to a folder that holds it would never end.
        if real in folders_above:
            raise ExtensionBundleError(
                f"extension path '{relative_path}' is a symlink to a folder that holds it ('{real}')"
            )
        for name in sorted(os.listdir(path)):
            visit(os.path.join(relative_path, name), folders_above | {real})

    visit(relative, frozenset())


def _normalize_member(member: tarfile.TarInfo) -> tarfile.TarInfo:
    member.uid = _ARCHIVE_UID
    member.gid = _ARCHIVE_GID
    member.uname = ''
    member.gname = ''
    member.mtime = _ARCHIVE_MTIME
    return member


def build_bundle(config_dir: str,
                 relative_paths: list[str],
                 archive_path: str,
                 enforce_configmap_limit: bool = True) -> int:
    """Write a gzip tar of relative_paths (member names as given) and return
    its size in bytes. Writes nothing and returns 0 when the list is empty.

    Symlinks are packed as the content they point to. Raises
    ExtensionBundleError, leaving no file behind, when a symlink dangles or
    points outside the config folder, and when the archive is over
    CONFIGMAP_MAX_BYTES, so the deploy stops before `kubectl apply` does.
    enforce_configmap_limit=False drops that last check, for the docker
    deploy, which mounts the config folder and ships no ConfigMap.
    """
    if not relative_paths:
        return 0
    for relative in relative_paths:
        _check_links(config_dir, relative)
    try:
        with open(archive_path, 'wb') as raw:
            # tarfile's own 'w:gz' writes the file name and the current time
            # into the gzip header, which would change the bytes every run.
            with gzip.GzipFile(filename='', mode='wb', fileobj=raw, mtime=_ARCHIVE_MTIME) as compressed:
                # dereference: store what links point to (checked above), and
                # no hard-link members either, only plain files and folders.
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
    if enforce_configmap_limit and size > CONFIGMAP_MAX_BYTES:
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
                                     description="Pack a config's extension files for the k3s deploy")
    parser.add_argument('config_dir', help=f'folder holding {CONFIG_FILE_NAME}')
    parser.add_argument('archive_path', help='archive to write; not created when there is nothing to pack')
    parser.add_argument('--no-size-limit',
                        action='store_true',
                        help='skip the ConfigMap size limit, for a deploy that ships no ConfigMap (docker)')
    args = parser.parse_args(argv)

    try:
        with open(os.path.join(args.config_dir, CONFIG_FILE_NAME)) as f:
            config = yaml.safe_load(f) or {}
        paths = collect_extension_paths(config, args.config_dir)
        build_bundle(args.config_dir,
                     paths,
                     args.archive_path,
                     enforce_configmap_limit=not args.no_size_limit)
    except (ExtensionBundleError, OSError, yaml.YAMLError) as e:
        print(f"error: {e}", file=sys.stderr)
        return _EXIT_ERROR
    return _EXIT_OK


if __name__ == '__main__':
    sys.exit(main())
