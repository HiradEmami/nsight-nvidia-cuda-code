#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""bin/nsight launching a Claude session: create, resume, review and how an agent's exit shows,
against local git repositories and a fake podman."""
import json
import os
import shutil
import signal
from pathlib import Path
import subprocess
import tempfile
import time
import unittest

from tests.helpers import write_test_presets, installed_libexec

ROOT = Path(__file__).resolve().parents[1]
NSIGHT = ROOT / 'bin/nsight'
MAIN_ID = '0b6e1d2c-3f4a-4b5c-8d9e-0123456789ab'

PODMAN = '''#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path
args = sys.argv[1:]
with open(os.environ['FAKE_PODMAN_LOG'], 'a') as f:
    f.write(json.dumps(args) + '\\n')
running_marker = Path(os.environ['FAKE_PODMAN_LOG'] + '.running')
if args[0] == '--version':
    print(os.environ.get('FAKE_PODMAN_VERSION', 'podman version 5.4.2'))
elif args[0] == 'ps':
    if os.environ.get('FAKE_AGENT_RUNNING') == '1' or running_marker.exists():
        print('active-container')
elif args[:2] == ['manifest', 'inspect']:
    if os.environ.get('FAKE_MANIFEST_EXIT', '0') != '0':
        sys.stderr.write(os.environ.get('FAKE_MANIFEST_SAYS', '') + '\\n')
        sys.exit(int(os.environ['FAKE_MANIFEST_EXIT']))
    print('{}')
elif args[:2] in (['pod', 'stop'], ['pod', 'rm']):
    print('b' * 64)  # podman prints the pod's ID
elif args[0] == 'exec':
    print('DROP')
elif args[0] == 'inspect' and os.environ.get('FAKE_AGENT_STARTED') == '1':
    print('false')  # State.StartedAt.IsZero: the agent container has started
elif args[:2] == ['container', 'exists']:
    sys.exit(1 if os.environ.get('FAKE_AGENT_EXIT') in ('125', '126', '127') else 0)
elif args[:2] == ['image', 'inspect']:
    print(json.dumps([{'Id': 'sha256:' + 'f' * 64, 'RepoDigests': []}]))
elif args[0] == 'run':
    if '--entrypoint' in args and '/bin/sh' in args:
        sys.exit(int(os.environ.get('FAKE_IMAGE_PROBE_EXIT', '0')))
    if '-dit' in args and os.environ.get('FAKE_AGENT_EXITS_AT_ONCE') != '1':
        running_marker.write_text('1')  # a detached agent keeps running
    if '-dit' in args:  # what podman says when the caller has no terminal
        sys.stderr.write('level=warning msg="The input device is not a TTY. The --tty and '
                         '--interactive flags might not work properly"\\n')
    if '--init' in args and os.environ.get('FAKE_AGENT_BLOCKS') == '1':
        Path(os.environ['FAKE_PODMAN_LOG'] + '.blocking').write_text('1')
        time.sleep(60)  # a foreground agent: it runs until the terminal goes away
    if '--init' in args:
        projects = [arg for arg in args if ':/home/nsight-user/.claude/projects/' in arg]
        if projects:
            # Only the session's own transcript directory is mounted: projects/<slug>.
            project = Path(projects[0].split(':/home/nsight-user/.claude/projects/')[0])
            project.mkdir(parents=True, exist_ok=True)
            (project / 'fake-main-id.jsonl').write_text('{}\\n')
        print('fake agent exit')
        sys.exit(int(os.environ.get('FAKE_AGENT_EXIT', '0')))
    print('fake container')
elif args[0] == 'attach':
    sys.exit(int(os.environ.get('FAKE_AGENT_EXIT', '0')))
'''


class LauncherTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / 'home'
        self.home.mkdir()
        self.sessions = self.root / 'sessions'
        self.sessions.mkdir()
        self.nsight_home = self.root / 'nsight'
        self.nsight_home.mkdir()
        write_test_presets(self.nsight_home)
        (self.nsight_home / 'provider').mkdir()
        for agent in ('claude', 'codex'):
            (self.nsight_home / 'provider' / (agent + '.toml')).write_text(
                'preset = "gateway"\ncredential = "api-key"\n')
            (self.nsight_home / 'credentials' / agent).mkdir(parents=True, mode=0o700)
            secret = self.nsight_home / 'credentials' / agent / 'secret'
            secret.write_text('test-key-0123456789\n')
            secret.chmod(0o600)
        fake_bin = self.root / 'bin'
        fake_bin.mkdir()
        (fake_bin / 'podman').write_text(PODMAN)
        (fake_bin / 'podman').chmod(0o755)
        for command in ('clear', 'tput'):
            (fake_bin / command).write_text(
                '#!/bin/sh\nexit "${FAKE_CLEAR_EXIT:-0}"\n' if command == 'clear'
                else '#!/bin/sh\nexit 0\n')
            (fake_bin / command).chmod(0o755)
        libexec = installed_libexec(self.root)
        self.log = self.root / 'podman.jsonl'
        self.env = {**os.environ, 'HOME': str(self.home), 'NSIGHT_HOME': str(self.nsight_home),
                    'NSIGHT_SESSIONS': str(self.sessions), 'NSIGHT_LIBEXEC': str(libexec),
                    'PATH': str(fake_bin) + os.pathsep + os.environ['PATH'],
                    'FAKE_PODMAN_LOG': str(self.log), 'TERM': 'dumb',
                    # The host's GPU is not the test's: the local helper starts no broker.
                    'NSIGHT_LOCAL_NVIDIA_SMI': shutil.which('false'),
                    # The fake agent's state is settled when podman returns.
                    'NSIGHT_HEADLESS_WAIT_S': '0'}
        self.source = self.root / 'source repo'
        self.git('init', '-b', 'main', str(self.source))
        self.git('-C', str(self.source), 'config', 'user.email', 'test@example.invalid')
        self.git('-C', str(self.source), 'config', 'user.name', 'Nsight AI Agent Test')
        (self.source / 'input.txt').write_text('source\n')
        self.git('-C', str(self.source), 'add', 'input.txt')
        self.git('-C', str(self.source), 'commit', '-m', 'Initial fixture')

    def git(self, *args):
        return subprocess.run(['git', *args], env=self.env, text=True,
                              capture_output=True, check=True)

    def nsight(self, *args, **overrides):
        if args[:2] == ('session', 'create') and '--environment' not in args:
            args = (*args, '--environment', 'registry.example/fixture-env:1')
        return subprocess.run([str(NSIGHT), *map(str, args)], env={**self.env, **overrides},
                              text=True, capture_output=True)

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def agent_call(self):
        return next(call for call in self.calls() if call[0] == 'run' and '--init' in call)

    def host_path(self, name='test-session'):
        return self.nsight_home / 'sessions' / name / 'host.json'

    def create_metadata(self):
        state = self.sessions / 'test-session' / '.nsight'
        state.mkdir(parents=True)
        path = self.host_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'name': 'test-session', 'source': str(self.source),
                                    'branch': 'nsight/test-session'}))
        (path.parent / 'main-agent-id').write_text(MAIN_ID + '\n')
        projects = self.nsight_home / 'projects' / '-home-nsight-user--nsight-sessions-test-session'
        projects.mkdir(parents=True, exist_ok=True)
        (projects / (MAIN_ID + '.jsonl')).write_text('{}\n')
        return state

    def test_create_starts_the_orchestrator_confined_with_only_its_transcripts(self):
        result = self.nsight('session', 'create', self.source)
        self.assertEqual(result.returncode, 0, result.stderr)
        call = self.agent_call()
        self.assertEqual(call[-7:-4] + call[-3:], ['nsight-agent-base', '--dangerously-skip-permissions',
                                                  '--session-id', '--agent', 'orchestrator', 'Begin.'])
        self.assertRegex(call[-4], r'^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$')
        self.assertIn('--cap-drop=ALL', call)
        projects = [arg for arg in call if '/.claude/projects' in arg]
        self.assertEqual(len(projects), 1, projects)
        self.assertRegex(projects[0], r'/projects/[^/:]+:/home/nsight-user/\.claude/projects/[^/:]+:rw$')

    def test_a_codex_session_starts_codex_confined_the_same_way(self):
        result = self.nsight('session', 'create', self.source, '--backend', 'codex')
        self.assertEqual(result.returncode, 0, result.stderr)
        call = self.agent_call()
        self.assertEqual(call[-3:], ['nsight-agent-base', '--codex', 'start'])
        self.assertIn('NSIGHT_BACKEND=codex', call)
        self.assertIn('--cap-drop=ALL', call)
        self.assertNotIn('--cap-add', ' '.join(call))
        name = Path(call[call.index('--workdir') + 1]).name
        self.assertEqual(json.loads(self.host_path(name).read_text())['backend'], 'codex')

    def test_create_flags_record_limits(self):
        result = self.nsight('session', 'create', self.source, '--max-cycles', '12',
                          '--cost-budget', 'alpha=20', '--cost-budget', 'beta=2.5')
        self.assertEqual(result.returncode, 0, result.stderr)
        name = Path(self.agent_call()[self.agent_call().index('--workdir') + 1]).name
        self.assertEqual(json.loads(self.host_path(name).read_text())['limits'],
                         {'max_cycles': 12, 'cost_usd': {'alpha': 20, 'beta': 2.5}})
        self.assertNotIn('limits', (self.sessions / name / '.nsight/session.yaml').read_text())
        for bad in (('--cost-budget', 'alpha'), ('--cost-budget', 'alpha=-1'),
                    ('--max-cost-usd', '5')):
            result = self.nsight('session', 'create', self.source, *bad)
            self.assertNotEqual(result.returncode, 0, bad)
        self.assertEqual([p.name for p in self.sessions.iterdir()], [name])  # nothing cloned

    def test_an_unconfigured_agent_does_not_block_the_other(self):
        (self.nsight_home / 'provider' / 'codex.toml').unlink()
        result = self.nsight('session', 'create', self.source, '--backend', 'codex')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('nsight configure codex', result.stderr)
        self.assertFalse([c for c in self.calls() if c[0] == 'pod' and c[1] == 'create'])
        self.assertEqual(list(self.sessions.iterdir()), [])  # nothing was cloned
        result = self.nsight('session', 'create', self.source)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('ANTHROPIC_API_KEY', (next(self.nsight_home.glob('sessions/*/provider.env'))).read_text())

    def test_the_agent_gets_the_hosts_provider_env_and_the_proxy_the_derived_allowlist(self):
        result = self.nsight('session', 'create', self.source)
        self.assertEqual(result.returncode, 0, result.stderr)
        name = Path(self.agent_call()[self.agent_call().index('--workdir') + 1]).name
        flat = ' '.join(self.agent_call())
        self.assertIn('%s/sessions/%s/provider.env:/etc/nsight/provider.env:ro' % (self.nsight_home, name), flat)
        proxy = next(c for c in self.calls() if c[0] == 'run' and '--cap-add' in ' '.join(c))
        self.assertIn('%s/sessions/%s/allowlist.derived:/etc/tinyproxy/allowlist.derived:ro'
                      % (self.nsight_home, name), ' '.join(proxy))

    def test_an_unknown_backend_in_the_host_record_stops_the_launch(self):
        self.create_metadata()
        meta = json.loads(self.host_path().read_text())
        self.host_path().write_text(json.dumps(dict(meta, backend='gpt-agent')))
        result = self.nsight('session', 'resume', 'test-session')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unsupported session backend: 'gpt-agent'", result.stderr)
        self.assertFalse([c for c in self.calls() if c[0] == 'run' and '--init' in c])

    MISSING = 'reading manifest no-such-tag in registry.example/fixture-env: manifest unknown'
    DENIED = 'reading manifest 1 in registry.example/fixture-env: requested access to the resource is denied'
    NO_HOST = 'pinging container registry registry.example: dial tcp: lookup registry.example: no such host'

    def manifest_calls(self):
        return [c for c in self.calls() if c[:2] == ['manifest', 'inspect']]

    def test_create_checks_the_image_resolves_before_it_makes_anything(self):
        result = self.nsight('session', 'create', self.source)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.manifest_calls(), [['manifest', 'inspect', 'registry.example/fixture-env:1']])
        calls = self.calls()
        first_made = next(i for i, c in enumerate(calls) if c[0] in ('run', 'pod'))
        self.assertLess(calls.index(self.manifest_calls()[0]), first_made)
        self.assertNotIn('could not check', result.stderr)

    def test_create_refuses_a_tag_that_does_not_exist_and_makes_nothing(self):
        result = self.nsight('session', 'create', self.source, FAKE_MANIFEST_EXIT='125', FAKE_MANIFEST_SAYS=self.MISSING)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('registry.example/fixture-env:1', result.stderr)
        self.assertIn('does not exist', result.stderr)
        self.assertEqual(list(self.sessions.iterdir()), [])  # no clone
        self.assertFalse([c for c in self.calls() if c[0] in ('run', 'pod')])  # no pod, no agent turn

    def test_create_refuses_an_image_the_host_has_no_login_for_and_names_the_way_past(self):
        result = self.nsight('session', 'create', self.source, FAKE_MANIFEST_EXIT='125', FAKE_MANIFEST_SAYS=self.DENIED)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('podman login registry.example', result.stderr)
        self.assertIn('--no-image-check', result.stderr)
        self.assertEqual(list(self.sessions.iterdir()), [])
        self.assertFalse([c for c in self.calls() if c[0] in ('run', 'pod')])

    def test_no_image_check_skips_the_registry_and_creates_the_session(self):
        result = self.nsight('session', 'create', self.source, '--no-image-check',
                          FAKE_MANIFEST_EXIT='125', FAKE_MANIFEST_SAYS=self.DENIED)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.manifest_calls(), [])
        self.assertTrue([c for c in self.calls() if c[0] == 'run'])

    def test_an_unreachable_registry_warns_and_the_session_is_created(self):
        result = self.nsight('session', 'create', self.source, FAKE_MANIFEST_EXIT='125', FAKE_MANIFEST_SAYS=self.NO_HOST)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('warning', result.stderr)
        self.assertIn('pulled when the first job runs', result.stderr)

    def test_create_refuses_a_podman_that_is_too_old_and_makes_nothing(self):
        result = self.nsight('session', 'create', self.source, FAKE_PODMAN_VERSION='podman version 3.4.4')
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('podman 3.4.4 is older than the 4.9', result.stderr)
        self.assertEqual(list(self.sessions.iterdir()), [])
        self.assertFalse([c for c in self.calls() if c[0] in ('run', 'pod', 'manifest')])

    def clone_identity(self, name):
        def get(key):
            r = subprocess.run(['git', '-C', str(self.sessions / name), 'config', '--local', key],
                               text=True, capture_output=True)
            return r.stdout.strip()
        return get('user.name'), get('user.email')

    def session_name(self, result):
        return next(l.split()[-1] for l in result.stdout.splitlines() if l.startswith('nsight: session'))

    def test_the_sources_git_identity_is_copied_into_the_clone_without_a_note(self):
        result = self.nsight('session', 'create', self.source)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.clone_identity(self.session_name(result)),
                         ('Nsight AI Agent Test', 'test@example.invalid'))
        self.assertNotIn('git identity', result.stderr)

    def test_a_host_with_no_git_identity_gets_a_default_one_and_is_told_how_to_set_its_own(self):
        for key in ('user.name', 'user.email'):
            self.git('-C', str(self.source), 'config', '--unset', key)
        result = self.nsight('session', 'create', self.source, GIT_CONFIG_NOSYSTEM='1')
        self.assertEqual(result.returncode, 0, result.stderr)
        name = self.session_name(result)
        self.assertEqual(self.clone_identity(name), ('nsight-agent', 'nsight-agent@localhost'))
        self.assertIn('no git identity', result.stderr)
        self.assertIn('git config --global user.name', result.stderr)
        self.assertIn('git -C %s config' % (self.sessions / name), result.stderr)

    def test_only_the_missing_half_of_the_identity_is_defaulted(self):
        self.git('-C', str(self.source), 'config', '--unset', 'user.email')
        result = self.nsight('session', 'create', self.source, GIT_CONFIG_NOSYSTEM='1')
        self.assertEqual(self.clone_identity(self.session_name(result)),
                         ('Nsight AI Agent Test', 'nsight-agent@localhost'))
        self.assertIn('no git user.email', result.stderr)

    def test_a_bad_reference_is_still_refused_by_its_syntax_first(self):
        result = self.nsight('session', 'create', self.source, '--environment', 'ubuntu:24.04')
        self.assertEqual(result.returncode, 1)
        self.assertIn('is not a registry image reference', result.stderr)
        self.assertEqual(self.manifest_calls(), [])

    def test_the_attached_agent_does_not_take_the_terminals_signals(self):
        # A hangup (the ssh connection dropped) reaches `podman run`/`attach` with the terminal;
        # forwarded, it stops the agent (exit 129) instead of leaving it running to reattach to.
        result = self.nsight('session', 'create', self.source)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('--sig-proxy=false', self.agent_call())

    def test_a_restart_with_resume_does_not_take_the_terminals_signals(self):
        self.create_metadata()
        result = self.nsight('session', 'resume', 'test-session')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('--sig-proxy=false', self.agent_call())

    def test_reattaching_does_not_take_the_terminals_signals(self):
        self.create_metadata()
        result = self.nsight('session', 'resume', 'test-session', FAKE_AGENT_RUNNING='1')
        self.assertEqual(result.returncode, 0, result.stderr)
        attach = [c for c in self.calls() if c[0] == 'attach']
        self.assertEqual(len(attach), 1, self.calls())
        self.assertIn('--sig-proxy=false', attach[0])

    def hang_up_a_create(self, **env):
        """Start `nsight session create` in its own process group with an agent that runs until
        signalled, then hang up its terminal: SIGHUP to the group, as the kernel does."""
        proc = subprocess.Popen(
            [str(NSIGHT), 'session', 'create', str(self.source), '--environment', 'registry.example/fixture-env:1'],
            env={**self.env, 'FAKE_AGENT_BLOCKS': '1', **env}, text=True, start_new_session=True,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        marker = Path(str(self.log) + '.blocking')
        end = time.monotonic() + 60
        while not marker.exists() and proc.poll() is None and time.monotonic() < end:
            time.sleep(0.05)
        self.assertTrue(marker.exists(), 'the agent never started')
        os.killpg(proc.pid, signal.SIGHUP)
        out, err = proc.communicate(timeout=60)
        return proc.returncode, out, err

    def test_a_hangup_after_the_agent_started_keeps_the_session_being_created(self):
        rc, out, err = self.hang_up_a_create(FAKE_AGENT_STARTED='1')
        self.assertEqual(rc, 129, err)
        self.assertNotIn('was not created', err)
        agent = self.agent_call()
        name = Path(agent[agent.index('--workdir') + 1]).name
        self.assertTrue((self.sessions / name).is_dir())
        self.assertTrue((self.nsight_home / 'sessions' / name / 'host.json').is_file())
        self.assertNotIn(['pod', 'rm', 'nsight-' + name], self.calls())  # nothing tore the pod down

    def test_a_hangup_before_the_agent_started_still_removes_what_was_made(self):
        rc, out, err = self.hang_up_a_create()
        self.assertNotEqual(rc, 0)
        self.assertIn('was not created', err)
        agent = self.agent_call()
        name = Path(agent[agent.index('--workdir') + 1]).name
        self.assertFalse((self.sessions / name).exists())

    def probe_integration(self):
        """NSIGHT_INTEGRATIONS with one hardware-like integration (no setup file): its status and
        its session helper log to the fake podman's log, so the calls show their order."""
        root = self.root / 'extra' / 'probe'
        (root / 'host').mkdir(parents=True)
        log = 'printf \'["%%s", "%%s"]\\n\' %s "$1" >> "$FAKE_PODMAN_LOG"\n'
        (root / 'host' / 'status').write_text(
            '#!/bin/sh\n' + log % 'status' + 'echo \'{"state": "ok", "summary": "probe"}\'\n')
        (root / 'host' / 'session').write_text('#!/bin/sh\n' + log % 'helper')
        for f in ('status', 'session'):
            (root / 'host' / f).chmod(0o755)
        (root / 'integration.toml').write_text(
            'name = "probe"\ndescription = "x"\n[host]\nsession = "host/session"\n'
            '[status]\nrun = "host/status"\n')
        return {'NSIGHT_INTEGRATIONS': str(root.parent)}

    def launch_steps(self):
        steps = []
        for c in self.calls():
            step = (c[0] if c[0] in ('status', 'helper') else 'pod' if c[:2] == ['pod', 'create']
                    else 'agent' if c[0] in ('run', 'attach') and ('--init' in c or c[0] == 'attach')
                    else None)
            if step and c[1:2] != ['stop']:
                steps.append(step if step != 'helper' else 'helper ' + c[1])
        return steps

    def test_each_launch_asks_which_integrations_are_set_up_once_before_the_brokers(self):
        env = self.probe_integration()
        result = self.nsight('session', 'create', self.source, **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.launch_steps(), ['status', 'pod', 'helper start', 'agent'])
        self.log.unlink()
        self.create_metadata()
        result = self.nsight('session', 'resume', 'test-session', **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.launch_steps(), ['status', 'pod', 'helper start', 'agent'])
        self.assertIs(json.loads(self.host_path().read_text())['integrations']['probe'], True)

    def test_a_reattach_starts_the_brokers_from_the_record_without_asking(self):
        env = self.probe_integration()
        self.create_metadata()
        record = json.loads(self.host_path().read_text())
        self.host_path().write_text(json.dumps(dict(record, integrations={'probe': False})))
        result = self.nsight('session', 'resume', 'test-session', FAKE_AGENT_RUNNING='1', **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.launch_steps(), ['agent'])

    def agent_calls(self):
        return [c for c in self.calls() if c[0] == 'run' and '--init' in c]

    def test_every_agent_start_is_confined_by_the_flags_file_and_granted_nothing_back(self):
        flags = subprocess.run([str(ROOT / 'libexec/nsight-agent-flags'), 'container'], text=True,
                               capture_output=True, check=True).stdout.splitlines()
        self.create_metadata()
        starts = {'create': ('session', 'create', self.source),
                  'create --headless': ('session', 'create', self.source, '--headless'),
                  'resume': ('session', 'resume', 'test-session'),
                  'resume --headless': ('session', 'resume', 'test-session', '--headless'),
                  'review': ('session', 'review', 'test-session')}
        for start, args in starts.items():
            with self.subTest(start=start):
                if self.log.exists():
                    self.log.unlink()
                Path(str(self.log) + '.running').unlink(missing_ok=True)
                result = self.nsight(*args)
                self.assertEqual(result.returncode, 0, result.stderr)
                calls = self.agent_calls()
                self.assertEqual(len(calls), 1, calls)
                for flag in flags:
                    self.assertIn(flag, calls[0])
                flat = ' '.join(calls[0])
                for bad in ('CAP_SYS_ADMIN', 'CAP_SETUID', 'CAP_SETGID', 'CAP_NET_ADMIN',
                            'seccomp=unconfined', '--privileged', '/dev/fuse', '--cap-add'):
                    self.assertNotIn(bad, flat)
                # Every broker takes the tools bundles from the host: the agent never mounts them.
                self.assertNotIn('%s/tools:' % self.nsight_home, flat)
                self.assertNotIn(str(self.nsight_home / 'credentials'), flat)

    def stub_socket_forward(self):
        """libexec/nsight-socket-forward as a stub that logs ["forward", VERB] to the fake podman's
        log and names /vm/sockets as the forwarded directory."""
        stub = Path(self.env['NSIGHT_LIBEXEC']) / 'nsight-socket-forward'
        stub.unlink()
        stub.write_text('#!/bin/sh\nprintf \'["forward", "%s"]\\n\' "$1" >> "$FAKE_PODMAN_LOG"\n'
                        '[ "$1" != mounts ] || echo /vm/sockets\n')
        stub.chmod(0o755)

    def test_the_helpers_and_the_forwarding_live_as_long_as_the_pod(self):
        env = self.probe_integration()
        self.stub_socket_forward()
        self.create_metadata()
        for args in (('session', 'create', self.source), ('session', 'resume', 'test-session'),
                     ('session', 'resume', 'test-session', '--headless')):
            with self.subTest(args=args[:2] + args[3:]):
                if self.log.exists():
                    self.log.unlink()
                Path(str(self.log) + '.running').unlink(missing_ok=True)
                result = self.nsight(*args, **env)
                self.assertEqual(result.returncode, 0, result.stderr)
                steps = [' '.join(c[:2]) if c[0] in ('helper', 'forward') else
                         'agent' if c in self.agent_calls() else ' '.join(c[:2]) if c[0] == 'pod' else None
                         for c in self.calls()]
                steps = [s for s in steps if s and s not in ('forward mounts', 'pod stop')]
                steps = steps[steps.index('pod create'):]  # a resume first clears what is left
                tail = ['pod rm', 'helper stop', 'forward stop'] if '--headless' not in args else []
                self.assertEqual(steps, ['pod create', 'helper start', 'forward start', 'agent', *tail])
                call = self.agent_calls()[0]
                self.assertIn('/vm/sockets:/run/nsight-sockets:ro', call)
                self.assertIn('NSIGHT_BROKER_SOCKET_DIR=/run/nsight-sockets', call)
                self.assertNotIn(env['NSIGHT_INTEGRATIONS'], ' '.join(call))

    def test_resume_restarts_the_saved_main_agent(self):
        self.create_metadata()
        result = self.nsight('session', 'resume', 'test-session')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.agent_call()[-2:], ['--resume', MAIN_ID])

    def test_resume_without_a_saved_main_agent_id_starts_no_pod(self):
        self.create_metadata()
        (self.host_path().parent / 'main-agent-id').unlink()
        result = self.nsight('session', 'resume', 'test-session')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("session 'test-session' cannot be resumed", result.stderr)
        self.assertFalse([c for c in self.calls() if c[0] == 'run' or c[:2] == ['pod', 'create']])

    def test_headless_resume_restarts_a_stopped_session_in_the_background(self):
        self.create_metadata()
        result = self.nsight('session', 'resume', 'test-session', '--headless', FAKE_CLEAR_EXIT='23')
        self.assertEqual(result.returncode, 0, result.stderr)
        call = self.agent_call()
        self.assertIn('-dit', call)
        self.assertNotIn('-it', call)
        self.assertIn('--resume', call)
        self.assertIn('nsight session resume test-session', result.stdout)  # how to attach to it
        self.assertNotIn(['pod', 'rm', 'nsight-test-session'], self.calls()[-3:])  # the new pod stays up

    def test_headless_resume_restarts_codex_too(self):
        self.create_metadata()
        meta = json.loads(self.host_path().read_text())
        self.host_path().write_text(json.dumps(dict(meta, backend='codex')))
        result = self.nsight('session', 'resume', 'test-session', '--headless')
        self.assertEqual(result.returncode, 0, result.stderr)
        call = self.agent_call()
        self.assertIn('-dit', call)
        self.assertEqual(call[-2:], ['--codex', 'resume'])

    def test_headless_resume_of_a_running_session_changes_nothing(self):
        self.create_metadata()
        result = self.nsight('session', 'resume', 'test-session', '--headless', FAKE_AGENT_RUNNING='1')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('already running', result.stdout)
        self.assertFalse([c for c in self.calls() if c[0] in ('run', 'attach', 'pod')])

    def test_a_failed_agent_leaves_its_output_on_screen(self):
        # A failing clear would show (exit 23): it is not run after an agent that failed.
        result = self.nsight('session', 'create', self.source, FAKE_CLEAR_EXIT='23',
                          FAKE_AGENT_EXIT='5')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('the agent exited with status 5; its output is above', result.stderr)
        agent = self.agent_call()
        name = Path(agent[agent.index('--workdir') + 1]).name
        self.assertIn(['pod', 'rm', 'nsight-' + name], self.calls())

    def test_a_clean_exit_clears_the_screen(self):
        result = self.nsight('session', 'create', self.source, FAKE_CLEAR_EXIT='23')
        self.assertNotEqual(result.returncode, 0)  # clear ran, and its failure shows
        self.assertNotIn('the agent exited', result.stderr)

    def test_headless_starts_the_agent_detached_and_leaves_the_terminal_alone(self):
        # A failing clear would show (exit 23): a headless start never touches the terminal.
        result = self.nsight('session', 'create', self.source, '--headless', FAKE_CLEAR_EXIT='23')
        self.assertEqual(result.returncode, 0, result.stderr)
        call = self.agent_call()
        self.assertIn('-dit', call)  # detached, with a pty inside for the TUI and a later attach
        self.assertNotIn('-it', call)
        self.assertNotIn('--detach-keys', call)
        self.assertEqual(call[-7:-4] + call[-3:], ['nsight-agent-base', '--dangerously-skip-permissions',
                                                  '--session-id', '--agent', 'orchestrator', 'Begin.'])
        self.assertRegex(call[-4], r'^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$')
        name = Path(call[call.index('--workdir') + 1]).name
        self.assertIn('nsight session resume ' + name, result.stdout)
        self.assertNotIn('detach   ctrl', result.stdout)
        self.assertNotIn('\x1b', result.stdout + result.stderr)
        self.assertNotIn(['pod', 'rm', 'nsight-' + name], self.calls())  # the pod stays up

    def test_a_flag_that_is_wrong_is_a_usage_error_naming_it(self):
        env = 'registry.example/fixture-env:1'
        cases = [  # (arguments, what the message names)
            (('--environment', env, '--backend', 'bogus'), '--backend requires claude or codex'),
            (('--environment',), '--environment requires a registry image reference'),
            (('--environment', env, '--branch'), '--branch requires'),
            (('--environment', env, '--alias'), '--alias requires'),
            (('--environment', env, '--mount'), '--mount requires'),
            (('--environment', env, '--build'), '--build requires a value'),
            (('--environment', env, '--cost-budget'), '--cost-budget requires a value'),
            (('--environment', env, '--cost-budget', 'inference'), "--cost-budget takes <meter>=<usd>: 'inference'"),
            (('--environment', env, '--cost-budget', 'inference=abc'),
             '--cost-budget inference=abc: limits.cost_usd.inference must be a number'),
            (('--environment', env, '--cost-budget', 'inference=-1'), '--cost-budget inference=-1:'),
            (('--environment', env, '--cost-budget', 'Bad=1'), '--cost-budget Bad=1:'),
            (('--environment', env, '--max-cycles', '0'), '--max-cycles 0: limits.max_cycles must be'),
        ]
        for args, message in cases:
            with self.subTest(args=args):
                result = self.nsight('session', 'create', self.source, *args)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn(message, result.stderr)
                self.assertFalse([c for c in self.calls() if c[0] == 'run'])  # nothing was started

    def test_a_create_without_an_environment_is_a_usage_error(self):
        result = subprocess.run([str(NSIGHT), 'session', 'create', str(self.source)], env=self.env,
                                text=True, capture_output=True)  # self.nsight would add one
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('--environment is required', result.stderr)
        self.assertFalse([c for c in self.calls() if c[0] == 'run'])

    def test_a_spec_file_that_is_wrong_is_not_a_usage_error(self):
        bad = self.root / 'spec.yaml'
        bad.write_text('limits:\n  max_cycles: 0\n')
        result = self.nsight('session', 'create', self.source, '--spec', bad)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('session spec rejected', result.stderr)

    def test_headless_without_a_terminal_shows_no_podman_tty_warning(self):
        # -t stays (a later attach needs the pty); podman's complaint about the caller having no
        # terminal is dropped.
        for args in (('session', 'create', self.source, '--headless'),
                     ('session', 'resume', 'test-session', '--headless')):
            with self.subTest(args=args[:2]):
                if args[1] == 'resume':
                    self.create_metadata()
                result = self.nsight(*args)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('-dit', self.agent_call())
                self.assertNotIn('not a TTY', result.stdout + result.stderr)
                self.assertNotIn('level=warning', result.stdout + result.stderr)
                Path(str(self.log) + '.running').unlink(missing_ok=True)

    def test_leaving_a_session_prints_no_pod_ids(self):
        # podman pod stop and rm print the pod's ID: the launcher's own words are all there is.
        self.create_metadata()
        for env in ({}, {'FAKE_AGENT_EXIT': '5'}):
            with self.subTest(env=env):
                result = self.nsight('session', 'resume', 'test-session', **env)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(['pod', 'rm', 'nsight-test-session'], self.calls())  # it tore down
                self.assertNotRegex(result.stdout + result.stderr, r'[0-9a-f]{64}')
                Path(str(self.log) + '.running').unlink(missing_ok=True)

    def test_a_headless_codex_session_starts_the_same_way(self):
        result = self.nsight('session', 'create', self.source, '--backend', 'codex', '--headless')
        self.assertEqual(result.returncode, 0, result.stderr)
        call = self.agent_call()
        self.assertIn('-dit', call)
        self.assertEqual(call[-2:], ['--codex', 'start'])

    def test_a_headless_agent_that_does_not_stay_up_stops_the_pod_and_fails(self):
        result = self.nsight('session', 'create', self.source, '--headless', FAKE_AGENT_EXITS_AT_ONCE='1')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('did not stay up', result.stderr)
        agent = self.agent_call()
        name = Path(agent[agent.index('--workdir') + 1]).name
        self.assertIn(['pod', 'rm', 'nsight-' + name], self.calls())
        self.assertTrue([c for c in self.calls() if c[0] == 'logs'])  # its output is shown

    def test_a_headless_agent_podman_never_made_shows_no_log_and_removes_what_was_made(self):
        result = self.nsight('session', 'create', self.source, '--headless', FAKE_AGENT_EXIT='125',
                             FAKE_AGENT_EXITS_AT_ONCE='1')
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('did not stay up', result.stderr)
        self.assertIn('was not created', result.stderr)
        self.assertFalse([c for c in self.calls() if c[0] == 'logs'])
        agent = self.agent_call()
        self.assertFalse((self.sessions / Path(agent[agent.index('--workdir') + 1]).name).exists())

    def test_review_runs_on_a_read_only_clone(self):
        state = self.create_metadata()
        (state / 'skills/profiler').mkdir(parents=True)
        result = self.nsight('session', 'review', 'test-session')
        self.assertEqual(result.returncode, 0, result.stderr)
        call = self.agent_call()
        self.assertIn('nsight-test-session-review', call)
        self.assertTrue(any(':/home/nsight-user/.nsight-sessions/test-session:ro' in arg for arg in call))
        self.assertTrue(any('/.claude/skills/profiler:ro' in arg for arg in call))
        self.assertIn(['pod', 'rm', 'nsight-test-session-review'], self.calls())


if __name__ == '__main__':
    unittest.main()
