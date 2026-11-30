"""v0.6 Step 5 (S5.1) tests: portable pre-production `synapse-architect` skill and AGENTS.md links."""
from __future__ import annotations

from pathlib import Path
import re
import unittest

BASE = Path(__file__).resolve().parents[1]
SKILL_PATH = BASE / 'examples' / 'skills' / 'synapse-architect' / 'SKILL.md'
AGENTS_PATH = BASE / 'AGENTS.md'

_PRIVATE_PATTERNS = (
    re.compile(r'(?:[A-Za-z]:[\\/]+Users[\\/]+(?!Public\b|YOUR_USER\b)[^\s"\r\n]+|/(?:Users|home)/[A-Za-z0-9_. -]+/)'),
    re.compile(r'-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----'),
    re.compile(r'(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,}|sk-[A-Za-z0-9]{32,})'),
)


class V06Step5SkillTests(unittest.TestCase):
    def test_portable_architect_skill_shipped_frontmatter_and_phases(self):
        self.assertTrue(SKILL_PATH.is_file(), 'examples/skills/synapse-architect/SKILL.md must exist')
        body = SKILL_PATH.read_text(encoding='utf-8')

        # Valid YAML frontmatter matching `synapse-calibrate` conventions
        m = re.match(r'^---\n(.*?)\n---\n', body, re.S)
        self.assertIsNotNone(m, 'SKILL.md must start with YAML frontmatter delimited by ---')
        fm = m.group(1)
        self.assertIn('name: synapse-architect', fm)
        self.assertRegex(fm, r'(?m)^description:\s+\S+')

        # Non-negotiable security & human-governance guardrails
        for required in (
            'untrusted_source_text',
            'candidate_notices',
            '--author',
            'never `agent`',
            '[visibility]',
            'role preview',
            'explicit_links',
        ):
            self.assertIn(required, body)

        # All 4 pre-production phases present
        for phase in ('Phase 1', 'Phase 2', 'Phase 3', 'Phase 4'):
            self.assertIn(phase, body)

        # v0.6 commands, config keys, and handover flags covered
        for cmd in (
            'doctor --source',
            'prefer_text_twins',
            'snapshot_folders',
            '[tabular]',
            '[telemetry]',
            '--alert',
            '--expires',
            '--for-role',
            '--seed-glossary',
            'bridge --lint',
            'atlas eval',
            'evals.jsonl',
            'forbidden_paths',
            '--toolset',
            'SynapseClient',
            'events --verify',
            'calibrate stats',
        ):
            self.assertIn(cmd, body)

        # Confirmed structural link kinds exposed safely on external roles (Constraint R2)
        for kind in (
            'eccezione_deroga',
            'prerequisito_vincolo',
            'biforcazione_caso',
            'ambito_applicazione',
            'sostituzione_versione',
        ):
            self.assertIn(kind, body)

    def test_architect_skill_contains_no_private_paths_or_secrets(self):
        body = SKILL_PATH.read_text(encoding='utf-8')
        for pat in _PRIVATE_PATTERNS:
            self.assertIsNone(pat.search(body), f'Unexpected private/secret pattern matched: {pat.pattern}')

    def test_agents_md_links_architect_skill_and_keeps_solo_path(self):
        agents_text = AGENTS_PATH.read_text(encoding='utf-8')
        self.assertIn('examples/skills/synapse-architect/SKILL.md', agents_text)
        self.assertIn('examples/skills/synapse-calibrate/SKILL.md', agents_text)
        self.assertIn('**Solo**: skip roles completely', agents_text)


if __name__ == '__main__':
    unittest.main()
