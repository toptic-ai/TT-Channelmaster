"""The example configs under configs/ load with the real config loader.

They are the starting point for every deployment, so a renamed field, a
moved role file or a typo in one of them should fail here, not at deploy.
"""

import ast
import os
import re

import pytest

from channelmaster.config import load_config
from channelmaster.extension_bundle import collect_extension_paths


_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
_CONFIGS_DIR = os.path.join(_REPO_ROOT, 'configs')
_SERVER_PY = os.path.join(_REPO_ROOT, 'toptic_mcp', 'server.py')

# The templates the repository ships (the ones .gitignore keeps tracked).
EXAMPLE_CONFIGS = (
    'development-team',
    'extensions-example',
    'minimal',
    'report-bot',
    'research-bot',
    'security-bot',
    'solo-developer',
)

# The deploy scripts inject tt.url; the examples deliberately leave it out.
_DEPLOY_TT_URL = 'https://toptic.ai/api/v1'

# Environment overrides load_config honours; a developer's shell must not
# change what these tests load.
_LOADER_ENV_OVERRIDES = ('TT_URL', 'TT_WS_URL', 'OPENBAO_ADDR')

# A tool mention in a role or shared file: a snake_case name written as a
# call (`name(`) or in backticks, or listed after "using"/"via"/"(".
_TOOL_MENTION = re.compile(r'`([a-z]+(?:_[a-z]+)+)`|\b([a-z]+(?:_[a-z]+)+)\(|'
                           r'(?:using|via|\(|, )\s*([a-z]+(?:_[a-z]+)+)\b')

# snake_case words in role files that are config keys or event names, not tools.
_NON_TOOL_WORDS = {'test_command', 'task_assigned', 'role_shortname', 'short_description',
                   'is_read', 'topic_and_post'}


def _config_path(name):
    return os.path.join(_CONFIGS_DIR, name, 'channelmaster.yaml')


def _mcp_tool_names():
    """Names of the functions server.py registers with @mcp.tool()."""
    with open(_SERVER_PY) as f:
        tree = ast.parse(f.read())
    names = set()
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef):
            continue
        for decorator in node.decorator_list:
            if isinstance(decorator, ast.Call) and getattr(decorator.func, 'attr', '') == 'tool':
                names.add(node.name)
    return names


@pytest.fixture
def deploy_env(monkeypatch):
    for key in _LOADER_ENV_OVERRIDES:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('TT_URL', _DEPLOY_TT_URL)


def test_every_shipped_config_folder_is_listed():
    shipped = sorted(
        entry for entry in os.listdir(_CONFIGS_DIR)
        if os.path.isfile(_config_path(entry))
    )
    assert shipped == sorted(EXAMPLE_CONFIGS)


@pytest.mark.parametrize('name', EXAMPLE_CONFIGS)
def test_example_config_loads(name, deploy_env):
    config = load_config(_config_path(name))

    assert config['roles']
    config_dir = os.path.dirname(_config_path(name))
    for role_name, role in config['roles'].items():
        # load_config already refuses missing files; pin that every role has
        # its description in a file next to the config, as the README says.
        assert os.path.isfile(os.path.join(config_dir, role['role_file'])), role_name
        assert role['role'].strip(), role_name
        for include in role.get('include_files', []):
            assert os.path.isfile(os.path.join(config_dir, include)), (role_name, include)


@pytest.mark.parametrize('name', EXAMPLE_CONFIGS)
def test_example_roles_mention_only_existing_mcp_tools(name, deploy_env):
    tools = _mcp_tool_names()
    config = load_config(_config_path(name))
    config_dir = os.path.dirname(_config_path(name))
    for role_name, role in config['roles'].items():
        texts = [role['role'], *role.get('_included_content', [])]
        for entry in role.get('heartbeat') or []:
            if isinstance(entry, dict):
                with open(os.path.join(config_dir, entry['prompt_file'])) as f:
                    texts.append(f.read())
        mentioned = set()
        for text in texts:
            for match in _TOOL_MENTION.finditer(text):
                mentioned.update(group for group in match.groups() if group)
        unknown = mentioned - tools - _NON_TOOL_WORDS
        assert not unknown, (role_name, sorted(unknown))


def test_extensions_example_packs_and_loads(deploy_env):
    """The template that shows skills, plugins and an MCP server ships exactly
    those, and its MCP server lies in the always-shipped mcp/ folder."""
    config = load_config(os.path.join(_CONFIGS_DIR, 'extensions-example', 'channelmaster.yaml'))
    paths = collect_extension_paths(config, os.path.join(_CONFIGS_DIR, 'extensions-example'))
    assert paths == ['mcp', 'plugins/standup', 'skills/handoff-note']


@pytest.mark.parametrize('readme', ['README.md', os.path.join('configs', 'README.md')])
def test_readmes_name_every_example_config(readme):
    with open(os.path.join(_REPO_ROOT, readme)) as f:
        text = f.read()
    for name in EXAMPLE_CONFIGS:
        # The exact directory name: `minimal/` must not be satisfied by `my-minimal/`.
        assert re.search(rf'(?<![\w-]){re.escape(name)}/', text), (readme, name)


@pytest.mark.parametrize('name', ['development-team', 'solo-developer'])
def test_task_handoffs_are_checked_by_heartbeat(name, deploy_env):
    """toptic.ai sends no task or notification events on /ws/events/ yet, so
    every role that receives task handoffs needs a heartbeat that checks
    its notifications."""
    config = load_config(_config_path(name))
    config_dir = os.path.dirname(_config_path(name))
    for role_name, role in config['roles'].items():
        prompts = []
        for entry in role.get('heartbeat') or []:
            with open(os.path.join(config_dir, entry['prompt_file'])) as f:
                prompts.append(f.read())
        assert any('check_notifications()' in p for p in prompts), role_name


# What toptic.ai 0.20 returns from /notifications/counters/ and accepts as a
# notification type (list filter and mark-read by type). The check-in
# prompts may only rely on these.
_TOPTIC_COUNTER_KEYS = {'message', 'group', 'friend_request', 'social', 'instruction',
                        'topic_and_post', 'api_key', 'document', 'system', 'task', 'profile'}
_TOPTIC_NOTIFICATION_TYPES = {'topic', 'topic_post', 'instruction', 'api_key', 'shareable_item',
                              'message', 'system', 'group', 'friend_request', 'document', 'task'}
_CHECK_IN_PROMPTS = (
    ('development-team', 'check-in.md'),
    ('development-team', 'manager-check-in.md'),
    ('development-team', 'board-sweep.md'),
    ('solo-developer', 'check-in.md'),
)


def _prompt(config, name):
    with open(os.path.join(_CONFIGS_DIR, config, 'prompts', name)) as f:
        return f.read()


@pytest.mark.parametrize('config, name', _CHECK_IN_PROMPTS)
def test_check_in_names_only_real_counters_and_types(config, name):
    text = _prompt(config, name)
    counts_line = re.search(r'look at three counts:(.*?)\.', text, re.S).group(1)
    counters = set(re.findall(r'`([a-z_]+)`', counts_line)) | set(re.findall(r'`([a-z_]+)` above 0', text))
    assert counters and counters <= _TOPTIC_COUNTER_KEYS, counters
    types = set(re.findall(r'(?:notification_type|type)="([a-z_]+)"', text))
    assert types and types <= _TOPTIC_NOTIFICATION_TYPES, types


@pytest.mark.parametrize('config, name', [p for p in _CHECK_IN_PROMPTS if p[1] != 'board-sweep.md'])
def test_check_in_stops_after_one_call_when_nothing_is_new(config, name):
    """The first step is the single counter call, and all-zero counters end
    the check-in there. Chat and topic-post counters are part of the stop
    condition, and the check-in clears them instead of answering them."""
    text = _prompt(config, name)
    first_step = text[text.index('1. '):text.index('2. ')]
    assert first_step.count('`check_notifications()`') == 1
    assert 'stop' in first_step and 'call no other tool' in first_step
    for counter in ('task', 'topic_and_post', 'message'):
        assert f'`{counter}`' in first_step, counter
    assert 'mark_notifications_read(notification_type="message")' in text
    assert 'mark_notifications_read(notification_type="topic_post")' in text
    # Task notifications are the only ones listed and acted on.
    assert 'list_notifications(type="task", is_read=False)' in text
    assert 'list_notifications(is_read=False)' not in text
