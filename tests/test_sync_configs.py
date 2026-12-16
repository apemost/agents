"""Integration tests for syncing repository config patches into user configs."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch


REPO_ROOT = Path(__file__).resolve().parents[1]
SYNC_SCRIPT = REPO_ROOT / "scripts" / "sync-configs.py"
INSTALL_SCRIPT = REPO_ROOT / "install.sh"
SKILL_TARGET_DIRS = (
    Path(".agents/skills"),
    Path(".claude/skills"),
)


class SyncConfigsTests(unittest.TestCase):
    """Verify config patch behavior through the sync script CLI."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.home = Path(self.temp_dir.name)

    def write_home_file(self, relative_path: str, content: str) -> Path:
        """Write a fixture beneath the isolated home directory."""
        path = self.home / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def run_sync(
        self,
        *arguments: str,
        script: Path = SYNC_SCRIPT,
        cwd: Path = REPO_ROOT,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Run the sync script against the isolated home directory."""
        env = os.environ.copy()
        env.pop("NO_COLOR", None)
        env.pop("CLICOLOR_FORCE", None)
        env.pop("CODEX_HOME", None)
        env.pop("XDG_CONFIG_HOME", None)
        env["HOME"] = str(self.home)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, str(script), *arguments],
            cwd=cwd,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

    def make_repo_fixture(self, name: str) -> Path:
        """Copy the sync script and config patches into an isolated repository."""
        repo = self.home / name
        shutil.copytree(REPO_ROOT / "config", repo / "config")
        (repo / "scripts").mkdir()
        shutil.copy2(SYNC_SCRIPT, repo / "scripts/sync-configs.py")
        return repo

    def load_sync_module(self):
        """Load the sync script as a module for deterministic fault injection."""
        module_name = f"_sync_configs_test_{id(self)}"
        spec = importlib.util.spec_from_file_location(module_name, SYNC_SCRIPT)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        self.addCleanup(sys.modules.pop, module_name, None)
        spec.loader.exec_module(module)
        return module

    @staticmethod
    def _is_staged_replacement(path: str | Path) -> bool:
        """Return whether a path contains staged replacement content."""
        name = Path(path).name
        return ".sync-configs-stage-" in name or name == "new-config"

    @staticmethod
    def _is_rollback_backup(path: str | Path) -> bool:
        """Return whether a path contains an original config for rollback."""
        name = Path(path).name
        return ".sync-configs-backup-" in name or name == "original-config"

    def managed_paths(self) -> list[Path]:
        """Return every user config path managed by the sync script."""
        return [
            self.home / ".claude/settings.json",
            self.home / ".codex/config.toml",
            self.home / ".codex/rules/agent.rules",
            self.home / ".gemini/antigravity-cli/settings.json",
            self.home / ".kimi-code/config.toml",
            self.home / ".config/opencode/cli.json",
            self.home / ".config/opencode/opencode.json",
        ]

    def test_opencode_preview_and_merge_preserve_provider_and_own_permissions(self) -> None:
        """Catch omitted OpenCode patches and unsafe permission-list merging."""
        original = {
            "model": "example/custom-model",
            "providers": {"example": {"options": {"baseURL": "http://localhost:1234"}}},
            "update": "auto",
            "permissions": [
                {"action": "shell", "resource": "*", "effect": "allow"},
            ],
        }
        target = self.write_home_file(".config/opencode/opencode.json", json.dumps(original))
        preview = self.run_sync("--preview")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertIn(str(target), preview.stdout)
        self.assertEqual(json.loads(target.read_text()), original)

        applied = self.run_sync()
        self.assertEqual(applied.returncode, 0, applied.stderr)
        result = json.loads(target.read_text())
        self.assertEqual(result["model"], original["model"])
        self.assertEqual(result["providers"], original["providers"])
        self.assertEqual(result["update"], "disable")
        self.assertEqual(
            result["permissions"][0],
            {"action": "shell", "resource": "*", "effect": "ask"},
        )
        self.assertIn(
            {"action": "shell", "resource": "git push *", "effect": "deny"},
            result["permissions"],
        )
        self.assertNotIn(original["permissions"][0], result["permissions"])

    def test_opencode_cli_preview_and_merge_preserve_custom_preferences(self) -> None:
        """Verify the CLI patch updates managed preferences and keeps user settings."""
        original = {
            "theme": {"name": "tokyonight"},
            "session": {"permissions": "prompt", "thinking": "show", "scrollbar": True},
        }
        target = self.write_home_file(".config/opencode/cli.json", json.dumps(original))
        patch = json.loads((REPO_ROOT / "config/opencode/cli.json").read_text())

        preview = self.run_sync("--preview")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertIn(str(target), preview.stdout)
        self.assertEqual(json.loads(target.read_text()), original)

        applied = self.run_sync()
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertEqual(
            json.loads(target.read_text()),
            {
                **original,
                **patch,
                "session": {**original["session"], **patch["session"]},
            },
        )

    def test_opencode_uses_xdg_config_home(self) -> None:
        """Catch writing OpenCode settings to a directory the client ignores."""
        config_home = self.home / "custom-config"
        result = self.run_sync(extra_env={"XDG_CONFIG_HOME": str(config_home)})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((config_home / "opencode/opencode.json").is_file())
        self.assertFalse((self.home / ".config/opencode/opencode.json").exists())
        self.assertEqual(
            json.loads((config_home / "opencode/cli.json").read_text()),
            json.loads((REPO_ROOT / "config/opencode/cli.json").read_text()),
        )
        self.assertFalse((self.home / ".config/opencode/cli.json").exists())

    def test_opencode_repairs_permission_order_even_when_values_match(self) -> None:
        """Catch treating reordered last-match-wins rules as unchanged."""
        config = json.loads((REPO_ROOT / "config/opencode/opencode.json").read_text())
        config["permissions"].reverse()
        target = self.write_home_file(".config/opencode/opencode.json", json.dumps(config))
        result = self.run_sync()
        self.assertEqual(result.returncode, 0, result.stderr)
        actual = json.loads(target.read_text())["permissions"]
        self.assertEqual(
            actual[0], {"action": "shell", "resource": "*", "effect": "ask"}
        )
        self.assertIn(
            {"action": "shell", "resource": "git push *", "effect": "deny"}, actual
        )

    def seed_custom_configs(self) -> None:
        """Create fixtures with unmanaged keys and stale managed list items."""
        self.write_home_file(
            ".claude/settings.json",
            json.dumps(
                {
                    "custom": {"keep": True},
                    "effortLevel": "low",
                    "permissions": {"allow": ["Bash(stale-managed:*)"]},
                    "hooks": {
                        "SessionStart": [
                            {"hooks": [{"type": "command", "command": "orca-hook"}]}
                        ]
                    },
                },
                indent=2,
            ),
        )
        self.write_home_file(
            ".codex/config.toml",
            """# Keep this user comment
custom_value = "keep"
model_reasoning_effort = "low"

[features]
custom_feature = true
memories = false

[[hooks.SessionStart]]
[[hooks.SessionStart.hooks]]
type = "command"
command = "orca-hook"
""",
        )
        self.write_home_file(
            ".codex/rules/default.rules",
            """# Keep this custom rule
prefix_rule(pattern=["custom"], decision="allow")
""",
        )
        self.write_home_file(
            ".codex/rules/agent.rules",
            'prefix_rule(pattern=["stale"], decision="allow")\n',
        )
        self.write_home_file(
            ".kimi-code/config.toml",
            """custom_value = "keep"
default_thinking = false

[thinking]
custom_mode = "keep"
mode = "off"

[[permission.rules]]
decision = "allow"
scope = "user"
pattern = "Bash(stale-managed*)"
""",
        )

    def test_sync_applies_patch_ownership_semantics(self) -> None:
        self.seed_custom_configs()

        preview = self.run_sync("--preview")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertEqual(
            [line for line in preview.stdout.splitlines() if "orca-hook" in line],
            [],
        )

        result = self.run_sync()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(all(path.is_file() for path in self.managed_paths()))

        claude_patch = json.loads(
            (REPO_ROOT / "config/claude/settings.json").read_text(encoding="utf-8")
        )
        claude = json.loads(
            (self.home / ".claude/settings.json").read_text(encoding="utf-8")
        )
        self.assertEqual(claude["custom"], {"keep": True})
        self.assertEqual(claude["effortLevel"], "low")
        self.assertEqual(
            claude["permissions"]["allow"],
            claude_patch["permissions"]["allow"],
        )
        self.assertIn(
            "Skill(apemost-skills:task-manager)", claude["permissions"]["allow"]
        )
        self.assertIn(
            "Skill(apemost-skills:use-subagents)", claude["permissions"]["allow"]
        )
        expected_hooks = {
            "SessionStart": [{"hooks": [{"type": "command", "command": "orca-hook"}]}]
        }
        self.assertEqual(claude["hooks"], expected_hooks)

        codex_path = self.home / ".codex/config.toml"
        codex_text = codex_path.read_text(encoding="utf-8")
        codex = tomllib.loads(codex_text)
        self.assertIn("# Keep this user comment", codex_text)
        self.assertEqual(codex["custom_value"], "keep")
        self.assertTrue(codex["features"]["custom_feature"])
        self.assertFalse(codex["features"]["memories"])
        self.assertEqual(codex["model_reasoning_effort"], "low")
        self.assertEqual(codex["hooks"], expected_hooks)

        kimi_patch = tomllib.loads(
            (REPO_ROOT / "config/kimi-code/config.toml").read_text(encoding="utf-8")
        )
        kimi = tomllib.loads(
            (self.home / ".kimi-code/config.toml").read_text(encoding="utf-8")
        )
        self.assertEqual(kimi["custom_value"], "keep")
        self.assertEqual(kimi["thinking"]["custom_mode"], "keep")
        # default_thinking is no longer managed by the patch, so the user's
        # unmanaged value (seeded as false) must be preserved verbatim.
        self.assertFalse(kimi["default_thinking"])
        self.assertEqual(
            kimi["permission"]["rules"],
            kimi_patch["permission"]["rules"],
        )

        default_rules_text = (self.home / ".codex/rules/default.rules").read_text(
            encoding="utf-8"
        )
        self.assertEqual(
            default_rules_text,
            """# Keep this custom rule
prefix_rule(pattern=["custom"], decision="allow")
""",
        )
        self.assertEqual(
            (self.home / ".codex/rules/agent.rules").read_bytes(),
            (REPO_ROOT / "config/codex/rules/agent.rules").read_bytes(),
        )

    def test_codex_plugin_preferences_preserve_settings_and_hooks(self) -> None:
        """Exercise both inline and regular TOML with existing Orca hooks."""
        skill = self.write_home_file(".agents/skills/task-manager/SKILL.md", "skill")
        hook = (
            '[[hooks.SessionStart]]\n'
            '[[hooks.SessionStart.hooks]]\n'
            'type = "command"\ncommand = "orca-hook"\ntimeout = 10\n'
        )
        for settings in (
            "skills = {}",
            "skills = { bundled = { enabled = false } }",
            'skills = { config = [{ name = "custom", enabled = true }] }',
            "skills.config = []",
            "[skills]\nconfig = []",
            '[[skills.config]]\nname = "custom"\nenabled = true',
        ):
            with self.subTest(settings=settings):
                original = f"{settings}\n\n{hook}"
                target = self.write_home_file(".codex/config.toml", original)
                expected = tomllib.loads(original)
                expected["skills"].setdefault("config", []).append(
                    {"path": str(skill.resolve()), "enabled": False}
                )

                result = self.run_sync("--prefer-codex-plugin-skills")

                self.assertEqual(result.returncode, 0, result.stderr)
                first = target.read_text(encoding="utf-8")
                self.assertEqual(tomllib.loads(first), expected)
                again = self.run_sync("--prefer-codex-plugin-skills")
                self.assertEqual(again.returncode, 0, again.stderr)
                self.assertEqual(target.read_text(encoding="utf-8"), first)

    def test_codex_plugin_preferences_reject_corrupt_serialization(self) -> None:
        """Reject invalid TOML and valid output that lost the original hooks."""
        self.write_home_file(".agents/skills/task-manager/SKILL.md", "skill")
        original = '[[hooks.SessionStart]]\nmatcher = "startup"\n'
        target = self.write_home_file(".codex/config.toml", original)
        module = self.load_sync_module()
        for output in ("skills = { config = path = 1 }", "skills = {}"):
            with (
                self.subTest(output=output),
                patch.object(module.Path, "home", return_value=self.home),
                patch.dict(os.environ, {"CODEX_HOME": str(target.parent)}),
                patch.object(module.tomlkit, "dumps", return_value=output),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()) as errors,
            ):
                result = module.main(["--prefer-codex-plugin-skills"])
                self.assertEqual(result, 1)
                self.assertIn(str(target), errors.getvalue())
                self.assertEqual(target.read_text(encoding="utf-8"), original)

    def test_sync_replaces_patch_managed_json_lists(self) -> None:
        claude_patch = json.loads(
            (REPO_ROOT / "config/claude/settings.json").read_text(encoding="utf-8")
        )
        claude_target = json.loads(json.dumps(claude_patch))
        claude_target["custom"] = {"keep": True}
        claude_target["sandbox"]["excludedCommands"].append("docker logs *")
        self.write_home_file(
            ".claude/settings.json",
            json.dumps(claude_target),
        )

        result = self.run_sync()

        self.assertEqual(result.returncode, 0, result.stderr)
        claude = json.loads(
            (self.home / ".claude/settings.json").read_text(encoding="utf-8")
        )
        self.assertEqual(claude["custom"], {"keep": True})
        self.assertEqual(
            claude["sandbox"]["excludedCommands"],
            claude_patch["sandbox"]["excludedCommands"],
        )

    def test_sync_replaces_patch_managed_toml_lists(self) -> None:
        kimi_patch = tomllib.loads(
            (REPO_ROOT / "config/kimi-code/config.toml").read_text(encoding="utf-8")
        )
        custom_rule = {
            "decision": "allow",
            "scope": "user",
            "pattern": "Bash(removed-upstream*)",
        }
        kimi_target = (
            'custom_value = "keep"\n\n'
            "[[permission.rules]]\n"
            'decision = "allow"\n'
            'scope = "user"\n'
            'pattern = "Bash(removed-upstream*)"\n'
        )
        self.write_home_file(".kimi-code/config.toml", kimi_target)

        result = self.run_sync()

        self.assertEqual(result.returncode, 0, result.stderr)
        kimi = tomllib.loads(
            (self.home / ".kimi-code/config.toml").read_text(encoding="utf-8")
        )
        self.assertEqual(kimi["custom_value"], "keep")
        self.assertNotIn(custom_rule, kimi["permission"]["rules"])
        self.assertEqual(kimi["permission"]["rules"], kimi_patch["permission"]["rules"])

    def test_preview_shows_removed_user_rule_without_writing_configs(self) -> None:
        """Catch a preview that hides a replaced rule or changes user files."""
        path = self.write_home_file(
            ".claude/settings.json",
            '{"permissions":{"allow":["Bash(custom:*)"]}}\n',
        )
        original = path.read_bytes()

        result = self.run_sync("--preview")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--- ", result.stdout)
        self.assertIn("+++ ", result.stdout)
        self.assertIn("Bash(custom:*)", result.stdout)
        self.assertNotIn("\x1b[", result.stdout)
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse(any(p.exists() for p in self.managed_paths()[1:]))

    def test_preview_reports_no_changes_without_writing(self) -> None:
        """Catch treating an unchanged preview as an applyable change."""
        first = self.run_sync()
        self.assertEqual(first.returncode, 0, first.stderr)
        before = {
            path: (path.read_bytes(), path.stat().st_mtime_ns)
            for path in self.managed_paths()
        }

        preview = self.run_sync("--preview")

        self.assertEqual(preview.returncode, 3, preview.stderr)
        self.assertIn("No config changes needed.", preview.stdout)
        self.assertEqual(
            {
                path: (path.read_bytes(), path.stat().st_mtime_ns)
                for path in self.managed_paths()
            },
            before,
        )

    def test_check_reports_pending_changes_without_writing(self) -> None:
        """Catch a change check that writes configs or omits pending changes."""
        result = self.run_sync("--check")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertFalse(any(path.exists() for path in self.managed_paths()))

    def test_check_reports_unchanged_configs_without_output(self) -> None:
        """Catch a change check that treats current configs as pending."""
        first = self.run_sync()
        self.assertEqual(first.returncode, 0, first.stderr)
        before = {
            path: (path.read_bytes(), path.stat().st_mtime_ns)
            for path in self.managed_paths()
        }

        result = self.run_sync("--check")

        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(
            {
                path: (path.read_bytes(), path.stat().st_mtime_ns)
                for path in self.managed_paths()
            },
            before,
        )

    def test_preview_colors_diff_when_forced(self) -> None:
        """Catch an uncolored diff in an interactive installation."""
        self.write_home_file(
            ".claude/settings.json",
            '{"permissions":{"allow":["Bash(custom:*)"]}}\n',
        )

        result = self.run_sync(
            "--preview",
            extra_env={"CLICOLOR_FORCE": "1", "TERM": "xterm"},
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(result.stdout, r"\x1b\[[0-9;]*m--- ")
        self.assertRegex(result.stdout, r"\x1b\[[0-9;]*m\+\+\+ ")
        self.assertRegex(result.stdout, r"\x1b\[[0-9;]*m@@ ")
        self.assertRegex(result.stdout, r"\x1b\[[0-9;]*m-.*Bash\(custom:\*\)")
        self.assertRegex(result.stdout, r"\x1b\[[0-9;]*m\+\s+\"autoMemoryEnabled\"")

    def test_no_color_disables_forced_diff_color(self) -> None:
        """Catch ANSI escapes in a user-requested plain-text preview."""
        result = self.run_sync(
            "--preview",
            extra_env={"CLICOLOR_FORCE": "1", "NO_COLOR": "", "TERM": "xterm"},
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("\x1b[", result.stdout)

    def test_second_sync_is_byte_for_byte_idempotent(self) -> None:
        self.seed_custom_configs()
        first = self.run_sync()
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertTrue(all(path.is_file() for path in self.managed_paths()))
        first_contents = {path: path.read_bytes() for path in self.managed_paths()}
        first_metadata = {
            path: (path.stat().st_ino, path.stat().st_mtime_ns)
            for path in self.managed_paths()
        }

        second = self.run_sync()

        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(
            {path: path.read_bytes() for path in self.managed_paths()},
            first_contents,
        )
        self.assertEqual(
            {
                path: (path.stat().st_ino, path.stat().st_mtime_ns)
                for path in self.managed_paths()
            },
            first_metadata,
        )
        self.assertEqual(second.stdout.count("unchanged"), len(self.managed_paths()))

    def test_sync_corrects_json_boolean_stored_as_integer(self) -> None:
        claude_patch = json.loads(
            (REPO_ROOT / "config/claude/settings.json").read_text(encoding="utf-8")
        )
        claude_target = json.loads(json.dumps(claude_patch))
        claude_target["sandbox"]["enabled"] = 1
        claude_path = self.write_home_file(
            ".claude/settings.json",
            json.dumps(claude_target),
        )

        result = self.run_sync()

        self.assertEqual(result.returncode, 0, result.stderr)
        claude = json.loads(claude_path.read_text(encoding="utf-8"))
        self.assertIs(claude["sandbox"]["enabled"], True)
        self.assertIn(f"updated: {claude_path}", result.stdout)

    def test_sync_corrects_toml_boolean_stored_as_integer(self) -> None:
        codex_patch = (REPO_ROOT / "config/codex/config.toml").read_text(
            encoding="utf-8"
        )
        codex_target = codex_patch.replace(
            "check_for_update_on_startup = false",
            "check_for_update_on_startup = 0",
            1,
        )
        codex_path = self.write_home_file(".codex/config.toml", codex_target)

        result = self.run_sync()

        self.assertEqual(result.returncode, 0, result.stderr)
        codex = tomllib.loads(codex_path.read_text(encoding="utf-8"))
        self.assertIs(codex["check_for_update_on_startup"], False)
        self.assertIn(f"updated: {codex_path}", result.stdout)

    def test_invalid_source_patch_reports_source_path(self) -> None:
        cases = (
            (
                "invalid-json-repo",
                Path("claude/settings.json"),
                "{ invalid json\n",
                "invalid JSON",
                self.home / ".claude/settings.json",
            ),
            (
                "invalid-toml-repo",
                Path("codex/config.toml"),
                "invalid toml = [\n",
                "invalid TOML",
                self.home / ".codex/config.toml",
            ),
        )
        for repo_name, relative_source, invalid_text, error_label, target in cases:
            with self.subTest(relative_source=relative_source):
                repo = self.make_repo_fixture(repo_name)
                source = repo / "config" / relative_source
                source.write_text(invalid_text, encoding="utf-8")

                result = self.run_sync(
                    script=repo / "scripts/sync-configs.py",
                    cwd=repo,
                )

                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"{error_label} in {source.resolve()}", result.stderr)
                self.assertNotIn(f"{error_label} in {target}", result.stderr)

    def test_later_staging_failure_does_not_update_earlier_config(self) -> None:
        claude_path = self.write_home_file(
            ".claude/settings.json",
            '{"effortLevel": "low"}\n',
        )
        original_claude = claude_path.read_bytes()
        self.write_home_file(".codex", "not a directory\n")

        result = self.run_sync()

        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(claude_path.read_bytes(), original_claude)
        self.assertNotIn("updated:", result.stdout)
        self.assertNotIn("created:", result.stdout)

    def test_commit_failure_rolls_back_earlier_config(self) -> None:
        self.seed_custom_configs()
        claude_path = self.home / ".claude/settings.json"
        original_claude = claude_path.read_bytes()
        claude_path.chmod(0o640)
        original_stat = claude_path.stat()
        module = self.load_sync_module()
        real_replace = module.os.replace
        commit_calls = 0

        def fail_second_replace(source: Path, target: Path) -> None:
            nonlocal commit_calls
            if self._is_staged_replacement(source):
                commit_calls += 1
                if commit_calls == 2:
                    raise OSError("injected commit failure")
            real_replace(source, target)

        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch.object(module.Path, "home", return_value=self.home),
            patch.object(module.os, "replace", side_effect=fail_second_replace),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            result = module.main()

        self.assertEqual(result, 1)
        self.assertEqual(claude_path.read_bytes(), original_claude)
        rolled_back_stat = claude_path.stat()
        self.assertEqual(rolled_back_stat.st_ino, original_stat.st_ino)
        self.assertEqual(rolled_back_stat.st_mtime_ns, original_stat.st_mtime_ns)
        self.assertEqual(rolled_back_stat.st_mode, original_stat.st_mode)
        self.assertEqual(rolled_back_stat.st_uid, original_stat.st_uid)
        self.assertEqual(rolled_back_stat.st_gid, original_stat.st_gid)
        self.assertIn("injected commit failure", stderr.getvalue())
        self.assertNotIn("updated:", stdout.getvalue())
        self.assertFalse(
            [path for path in self.home.rglob("*") if ".sync-configs-" in path.name]
        )

    def test_rollback_failure_retains_recovery_backup(self) -> None:
        self.seed_custom_configs()
        claude_path = self.home / ".claude/settings.json"
        original_claude = claude_path.read_bytes()
        claude_path.chmod(0o640)
        module = self.load_sync_module()
        real_replace = module.os.replace
        commit_calls = 0
        commit_failed = False

        def fail_commit_and_rollback(source: Path, target: Path) -> None:
            nonlocal commit_calls, commit_failed
            if self._is_staged_replacement(source):
                commit_calls += 1
                if commit_calls == 2:
                    commit_failed = True
                    raise OSError("injected commit failure")
            elif commit_failed and self._is_rollback_backup(source):
                raise OSError("injected rollback failure")
            real_replace(source, target)

        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch.object(module.Path, "home", return_value=self.home),
            patch.object(module.os, "replace", side_effect=fail_commit_and_rollback),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            result = module.main()

        backups = [
            path
            for path in self.home.rglob("*")
            if path.is_file() and self._is_rollback_backup(path)
        ]
        self.assertEqual(result, 1)
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), original_claude)
        self.assertEqual(backups[0].stat().st_mode & 0o777, 0o640)
        self.assertIn("injected rollback failure", stderr.getvalue())
        self.assertIn(str(backups[0]), stderr.getvalue())
        self.assertNotIn("updated:", stdout.getvalue())

    def test_staging_interrupt_cleans_temporary_directories(self) -> None:
        claude_path = self.write_home_file(
            ".claude/settings.json",
            '{"effortLevel": "low"}\n',
        )
        original_claude = claude_path.read_bytes()
        module = self.load_sync_module()

        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch.object(module.Path, "home", return_value=self.home),
            patch.object(module.os, "fsync", side_effect=KeyboardInterrupt),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
            self.assertRaises(KeyboardInterrupt),
        ):
            module.main()

        self.assertEqual(claude_path.read_bytes(), original_claude)
        self.assertFalse(
            [path for path in self.home.rglob("*") if ".sync-configs-" in path.name]
        )

    def test_backup_interrupt_leaves_originals_unchanged(self) -> None:
        self.seed_custom_configs()
        claude_path = self.home / ".claude/settings.json"
        codex_path = self.home / ".codex/config.toml"
        originals = {
            path: (path.read_bytes(), path.stat().st_ino, path.stat().st_mtime_ns)
            for path in (claude_path, codex_path)
        }
        module = self.load_sync_module()
        real_link = module.os.link
        link_calls = 0

        def interrupt_second_backup(source: Path, target: Path) -> None:
            nonlocal link_calls
            link_calls += 1
            if link_calls == 2:
                raise KeyboardInterrupt
            real_link(source, target)

        with (
            patch.object(module.Path, "home", return_value=self.home),
            patch.object(module.os, "link", side_effect=interrupt_second_backup),
            self.assertRaises(KeyboardInterrupt),
        ):
            module.main()

        for path, (content, inode, mtime_ns) in originals.items():
            self.assertEqual(path.read_bytes(), content)
            self.assertEqual(path.stat().st_ino, inode)
            self.assertEqual(path.stat().st_mtime_ns, mtime_ns)
        self.assertFalse(
            [path for path in self.home.rglob("*") if ".sync-configs-" in path.name]
        )

    def test_commit_interrupt_rolls_back_from_temporary_directory(self) -> None:
        self.seed_custom_configs()
        claude_path = self.home / ".claude/settings.json"
        original_content = claude_path.read_bytes()
        original_stat = claude_path.stat()
        module = self.load_sync_module()
        real_replace = module.os.replace
        commit_calls = 0

        def interrupt_second_commit(source: Path, target: Path) -> None:
            nonlocal commit_calls
            if self._is_staged_replacement(source):
                commit_calls += 1
                if commit_calls == 2:
                    raise KeyboardInterrupt
            real_replace(source, target)

        with (
            patch.object(module.Path, "home", return_value=self.home),
            patch.object(module.os, "replace", side_effect=interrupt_second_commit),
            self.assertRaises(KeyboardInterrupt),
        ):
            module.main()

        rolled_back_stat = claude_path.stat()
        self.assertEqual(claude_path.read_bytes(), original_content)
        self.assertEqual(rolled_back_stat.st_ino, original_stat.st_ino)
        self.assertEqual(rolled_back_stat.st_mtime_ns, original_stat.st_mtime_ns)
        self.assertEqual(rolled_back_stat.st_mode, original_stat.st_mode)
        self.assertEqual(rolled_back_stat.st_uid, original_stat.st_uid)
        self.assertEqual(rolled_back_stat.st_gid, original_stat.st_gid)
        self.assertFalse(
            [path for path in self.home.rglob("*") if ".sync-configs-" in path.name]
        )

    def test_staging_fsync_failure_cleans_temporary_files(self) -> None:
        for fail_at in (1, 2):
            with self.subTest(fail_at=fail_at):
                home = self.home / f"fsync-{fail_at}"
                claude_path = home / ".claude/settings.json"
                claude_path.parent.mkdir(parents=True)
                claude_path.write_text('{"effortLevel": "low"}\n', encoding="utf-8")
                module = self.load_sync_module()
                real_fsync = module.os.fsync
                fsync_calls = 0

                def fail_selected_fsync(file_descriptor: int) -> None:
                    nonlocal fsync_calls
                    fsync_calls += 1
                    if fsync_calls == fail_at:
                        raise OSError(f"injected fsync failure {fail_at}")
                    real_fsync(file_descriptor)

                stdout = io.StringIO()
                stderr = io.StringIO()
                with (
                    patch.object(module.Path, "home", return_value=home),
                    patch.object(module.os, "fsync", side_effect=fail_selected_fsync),
                    redirect_stdout(stdout),
                    redirect_stderr(stderr),
                ):
                    result = module.main()

                self.assertEqual(result, 1)
                self.assertIn(
                    f"injected fsync failure {fail_at}",
                    stderr.getvalue(),
                )
                self.assertNotIn("Traceback", stderr.getvalue())
                self.assertFalse(
                    [path for path in home.rglob("*") if ".sync-configs-" in path.name]
                )

    def test_cleanup_failure_uses_cli_error_format(self) -> None:
        self.seed_custom_configs()
        module = self.load_sync_module()

        stdout = io.StringIO()
        stderr = io.StringIO()
        result: int | None = None
        uncaught: OSError | None = None
        with (
            patch.object(module.Path, "home", return_value=self.home),
            patch.object(
                module.shutil,
                "rmtree",
                side_effect=OSError("injected cleanup failure"),
            ),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            try:
                result = module.main()
            except OSError as error:
                uncaught = error

        self.assertIsNone(uncaught)
        self.assertEqual(result, 1)
        self.assertIn("configs were committed", stderr.getvalue())
        self.assertIn("injected cleanup failure", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())
        self.assertNotIn("updated:", stdout.getvalue())

    def test_invalid_target_aborts_before_writing_any_config(self) -> None:
        claude_path = self.write_home_file(
            ".claude/settings.json", '{"effortLevel": "low"}\n'
        )
        original_claude = claude_path.read_bytes()
        self.write_home_file(".kimi-code/config.toml", "not valid toml = [\n")

        result = self.run_sync()

        self.assertNotEqual(result.returncode, 0)
        self.assertIn(".kimi-code/config.toml", result.stderr)
        self.assertEqual(claude_path.read_bytes(), original_claude)
        self.assertFalse((self.home / ".gemini/antigravity-cli/settings.json").exists())

    def test_legal_inline_table_and_multiline_string_are_preserved(self) -> None:
        codex_path = self.write_home_file(
            ".codex/config.toml",
            '''# Keep this user comment
description = """
[not-a-real-table]
"""
features = { memories = false, custom_feature = true }
''',
        )

        result = self.run_sync()

        self.assertEqual(result.returncode, 0, result.stderr)
        codex_text = codex_path.read_text(encoding="utf-8")
        codex = tomllib.loads(codex_text)
        self.assertIn("# Keep this user comment", codex_text)
        self.assertEqual(codex["description"], "[not-a-real-table]\n")
        self.assertFalse(codex["features"]["memories"])
        self.assertTrue(codex["features"]["custom_feature"])

    def test_agent_rules_are_exactly_managed_without_touching_default_rules(
        self,
    ) -> None:
        default_rules_path = self.write_home_file(
            ".codex/rules/default.rules",
            'prefix_rule(pattern=["user"], decision="prompt")\n',
        )
        original_default_rules = default_rules_path.read_bytes()
        agent_rules_path = self.write_home_file(
            ".codex/rules/agent.rules",
            'prefix_rule(pattern=["removed-upstream"], decision="allow")\n',
        )

        result = self.run_sync()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(default_rules_path.read_bytes(), original_default_rules)
        self.assertEqual(
            agent_rules_path.read_bytes(),
            (REPO_ROOT / "config/codex/rules/agent.rules").read_bytes(),
        )
        self.assertNotIn(
            "removed-upstream", agent_rules_path.read_text(encoding="utf-8")
        )

    def test_filesystem_errors_use_the_cli_error_format(self) -> None:
        self.write_home_file(".claude", "not a directory\n")

        result = self.run_sync()

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("sync-configs: error:", result.stderr)
        self.assertNotIn("Traceback", result.stderr)


class InstallScriptTests(unittest.TestCase):
    """Verify isolated installation and config sync behavior."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.home = Path(self.temp_dir.name)
        self.fake_bin = self.home / "fake-bin"
        self.fake_bin.mkdir()
        fake_npx = self.fake_bin / "npx"
        fake_npx.write_text(
            "#!/bin/sh\n"
            'printf "%s\\n" "$*" >> "$NPX_LOG"\n'
            'exit "${FAKE_NPX_EXIT:-0}"\n',
            encoding="utf-8",
        )
        fake_npx.chmod(0o755)
        self.npx_log = self.home / "npx-commands.log"
        self.plugin_log = self.home / "plugin-commands.log"

    def write_plugin_cli(self, name: str) -> None:
        executable = self.fake_bin / name
        executable.write_text(
            "#!/bin/sh\n"
            'printf "%s %s\\n" "${0##*/}" "$*" >> "$PLUGIN_LOG"\n',
            encoding="utf-8",
        )
        executable.chmod(0o755)

    def run_install(
        self,
        answer: str,
        *,
        path: str | None = None,
        script: Path = INSTALL_SCRIPT,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Run install.sh with isolated user state and scripted input."""
        env = os.environ.copy()
        env.pop("NO_COLOR", None)
        env.pop("CLICOLOR_FORCE", None)
        env.pop("CODEX_HOME", None)
        env.pop("OPENCODE_CONFIG_DIR", None)
        env.pop("XDG_CONFIG_HOME", None)
        env.pop("XDG_STATE_HOME", None)
        env["HOME"] = str(self.home)
        env["PATH"] = f"{self.fake_bin}:{path or '/usr/bin:/bin'}"
        env["NPX_LOG"] = str(self.npx_log)
        env["PLUGIN_LOG"] = str(self.plugin_log)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            ["bash", str(script)],
            cwd=self.home,
            env=env,
            input=answer,
            text=True,
            capture_output=True,
            check=False,
        )

    def instruction_symlink_paths(self) -> list[Path]:
        """Return the global instruction links created before optional skill sync."""
        return [
            self.home / ".claude/CLAUDE.md",
            self.home / ".codex/AGENTS.md",
            self.home / ".gemini/GEMINI.md",
            self.home / ".kimi-code/AGENTS.md",
            self.home / ".config/opencode/AGENTS.md",
        ]

    def test_installs_opencode_instructions_at_default_and_xdg_paths(self) -> None:
        """Catch missing global instructions or disagreement with config paths."""
        for config_home in (self.home / ".config", self.home / "custom-config"):
            with self.subTest(config_home=config_home):
                result = self.run_install(
                    "n\nn\nn\n", extra_env={"XDG_CONFIG_HOME": str(config_home)}
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                target = config_home / "opencode/AGENTS.md"
                self.assertTrue(target.is_symlink())
                self.assertEqual(target.resolve(), REPO_ROOT / "AGENTS.md")

    def test_skill_sync_installs_native_apemost_plugins(self) -> None:
        self.write_plugin_cli("claude")
        self.write_plugin_cli("codex")

        declined = self.run_install("n\nn\nn\n")
        self.assertEqual(declined.returncode, 0, declined.stderr)
        self.assertFalse(self.plugin_log.exists())

        result = self.run_install("n\nn\ny\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.plugin_log.is_file())
        calls = self.plugin_log.read_text(encoding="utf-8").splitlines()
        self.assertIn("claude plugin marketplace add apemost/skills", calls)
        self.assertIn("claude plugin install apemost-skills@apemost --scope user", calls)
        self.assertIn("codex plugin marketplace add apemost/skills", calls)
        self.assertIn("codex plugin add apemost-skills@apemost", calls)
        self.assertTrue(self.npx_log.is_file())
        for directory in (".claude", ".codex"):
            hook = self.home / directory / "hooks/session-start-task-manager.py"
            self.assertFalse(hook.is_symlink())

    def test_skill_sync_adds_opencode_recovery_alongside_existing_plugins(self) -> None:
        self.write_plugin_cli("opencode")
        root = self.home / "custom-config/opencode/plugins"
        root.mkdir(parents=True)
        existing = root / "apemost-skills.js"
        existing.write_text("// user-owned\n", encoding="utf-8")
        env = {"XDG_CONFIG_HOME": str(root.parent.parent)}

        declined = self.run_install("n\nn\nn\n", extra_env=env)
        self.assertEqual(declined.returncode, 0, declined.stderr)
        self.assertFalse(self.plugin_log.exists())

        result = self.run_install("n\nn\ny\n", extra_env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.plugin_log.is_file())
        self.assertEqual(
            self.plugin_log.read_text(encoding="utf-8").splitlines(),
            ["opencode plugin add github:apemost/skills#main"],
        )
        self.assertEqual(existing.read_text(encoding="utf-8"), "// user-owned\n")

    def test_opencode_migrates_only_its_old_link_after_success(self) -> None:
        config = self.home / "custom-opencode"
        link = config / "plugins/apemost-skills.js"
        link.parent.mkdir(parents=True)
        old_source = REPO_ROOT / "config/opencode/plugins/apemost-skills.js"
        link.symlink_to(old_source)
        env = {"OPENCODE_CONFIG_DIR": str(config)}
        self.write_plugin_cli("opencode")
        executable = self.fake_bin / "opencode"
        executable.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")

        failed = self.run_install("n\nn\ny\n", extra_env=env)
        self.assertNotEqual(failed.returncode, 0)
        self.assertEqual(link.readlink(), old_source)

        self.write_plugin_cli("opencode")
        retried = self.run_install("n\nn\ny\n", extra_env=env)
        self.assertEqual(retried.returncode, 0, retried.stderr)
        self.assertFalse(link.is_symlink())

        other = self.home / "my-plugin.js"
        link.symlink_to(other)
        repeated = self.run_install("n\nn\ny\n", extra_env=env)
        self.assertEqual(repeated.returncode, 0, repeated.stderr)
        self.assertEqual(link.readlink(), other)

    def test_codex_prefers_plugin_skills_without_removing_shared_skills(self) -> None:
        self.write_plugin_cli("codex")
        shared = self.home / ".agents/skills"
        names = ("task-manager", "use-subagents")
        for name in names:
            skill = shared / name / "SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_text(f"---\nname: {name}\n---\n", encoding="utf-8")
            for directory in (".claude/skills", ".gemini/config/skills"):
                link = self.home / directory / name
                link.parent.mkdir(parents=True, exist_ok=True)
                link.symlink_to(skill.parent, target_is_directory=True)
        (shared.parent / ".skill-lock.json").write_text(
            json.dumps(
                {
                    "version": 3,
                    "skills": {
                        name: {
                            "sourceType": "github",
                            "sourceUrl": "https://github.com/apemost/skills.git",
                        }
                        for name in names
                    }
                }
            ),
            encoding="utf-8",
        )
        codex_config = self.home / "custom-codex/config.toml"
        codex_config.parent.mkdir()
        codex_config.write_text(
            '[[skills.config]]\nname = "user-skill"\nenabled = false\n',
            encoding="utf-8",
        )
        env = {"CODEX_HOME": str(codex_config.parent)}
        for _ in range(2):
            result = self.run_install("n\nn\ny\n", extra_env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            config = tomllib.loads(codex_config.read_text(encoding="utf-8"))
            rules = config["skills"]["config"]
            self.assertEqual(rules[0], {"name": "user-skill", "enabled": False})
            self.assertCountEqual(
                rules[1:],
                [
                    {"path": str((shared / name / "SKILL.md").resolve()), "enabled": False}
                    for name in names
                ],
            )
            for name in names:
                self.assertTrue((shared / name / "SKILL.md").is_file())
        calls = self.npx_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            [call for call in calls if "task-manager" in call or "use-subagents" in call],
            ["skills update task-manager use-subagents --global --yes"] * 2,
        )

    def test_existing_instruction_file_is_preserved_when_overwrite_declined(
        self,
    ) -> None:
        """Catch silent replacement when the default answer is no."""
        target = self.home / ".claude/CLAUDE.md"
        target.parent.mkdir(parents=True)
        target.write_text("user-owned\n", encoding="utf-8")

        result = self.run_install("\nn\nn\n")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(target.is_symlink())
        self.assertEqual(target.read_text(encoding="utf-8"), "user-owned\n")
        self.assertTrue((self.home / ".codex/AGENTS.md").is_symlink())

    def test_relative_link_to_repository_is_unchanged_without_prompt(self) -> None:
        """Catch prompting for a link that already resolves to this repository."""
        target = self.home / ".claude/CLAUDE.md"
        target.parent.mkdir(parents=True)
        relative_source = os.path.relpath(
            REPO_ROOT / "AGENTS.md", target.parent.resolve()
        )
        target.symlink_to(relative_source)
        self.assertEqual(target.resolve(), REPO_ROOT / "AGENTS.md")

        result = self.run_install("n\nn\n")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(os.readlink(target), relative_source)
        self.assertNotIn("Overwrite existing", result.stdout)
        self.assertIn("unchanged link", result.stdout)

    def test_accepted_instruction_replacement_keeps_recoverable_original(self) -> None:
        """Catch accepted replacement that destroys an existing file."""
        target = self.home / ".claude/CLAUDE.md"
        target.parent.mkdir(parents=True)
        target.write_text("user-owned\n", encoding="utf-8")

        result = self.run_install("y\nn\nn\n")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(target.is_symlink())
        self.assertEqual(target.readlink(), REPO_ROOT / "AGENTS.md")
        backups = list(target.parent.glob("CLAUDE.md.backup.*/original"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(encoding="utf-8"), "user-owned\n")
        self.assertIn(str(backups[0]), result.stdout)

    def test_accepted_directory_replacement_keeps_directory_contents(self) -> None:
        """Catch ln placing a link inside an existing target directory."""
        target = self.home / ".claude/CLAUDE.md"
        target.mkdir(parents=True)
        (target / "note.txt").write_text("keep\n", encoding="utf-8")

        result = self.run_install("y\nn\nn\n")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(target.is_symlink())
        self.assertEqual(target.readlink(), REPO_ROOT / "AGENTS.md")
        backups = list(target.parent.glob("CLAUDE.md.backup.*/original/note.txt"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(encoding="utf-8"), "keep\n")

    def test_prepares_normal_skill_directories_for_installer(self) -> None:
        """Create only the directories used by the CLI installer."""
        result = self.run_install("n\n")

        self.assertEqual(result.returncode, 0, result.stderr)
        for relative_dir in SKILL_TARGET_DIRS:
            target_dir = self.home / relative_dir
            self.assertTrue(target_dir.is_dir())
            self.assertFalse(target_dir.is_symlink())
            self.assertEqual(list(target_dir.iterdir()), [])

        self.assertFalse((self.home / ".agents/.skill-lock.json").exists())

    def test_install_ignores_universal_agent_private_skill_paths(self) -> None:
        """Keep private skill paths untouched when agents use the shared directory."""
        private_paths = (
            self.home / ".codex/skills",
            self.home / ".gemini/antigravity-cli/skills",
            self.home / ".config/opencode/skills",
        )
        for target in private_paths:
            source = self.home / f"external-{target.parent.name}-skills"
            source.mkdir()
            target.parent.mkdir(parents=True, exist_ok=True)
            target.symlink_to(source, target_is_directory=True)

        result = self.run_install("n\nn\n")

        self.assertEqual(result.returncode, 0, result.stderr)
        for target in private_paths:
            self.assertTrue(target.is_symlink())
            self.assertTrue(target.readlink().is_dir())

    def test_install_refuses_existing_shared_skill_directory_link(self) -> None:
        """Do not convert any existing shared skill directory link into a directory."""
        target = self.home / ".agents/skills"
        target.parent.mkdir(parents=True)
        source = self.home / "external-skills"
        source.mkdir()
        target.symlink_to(source, target_is_directory=True)

        result = self.run_install("n\nn\n")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("skill directory is a symlink", result.stderr)
        self.assertTrue(target.is_symlink())
        self.assertEqual(target.readlink(), source)
        self.assertFalse((self.home / ".claude/CLAUDE.md").exists())

    def test_install_adds_missing_skills_before_updating_existing_ones(self) -> None:
        """Catch the wrong integration flags or updating before missing installs."""
        skill = self.home / ".agents/skills/agent-browser/SKILL.md"
        for directory in SKILL_TARGET_DIRS:
            target = self.home / directory / "agent-browser/SKILL.md"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("---\nname: agent-browser\n---\n", encoding="utf-8")
        antigravity = self.home / ".gemini/config/skills/agent-browser"
        antigravity.parent.mkdir(parents=True)
        antigravity.symlink_to(skill.parent, target_is_directory=True)
        lock = self.home / ".agents/.skill-lock.json"
        lock.write_text(
            json.dumps(
                {
                    "version": 3,
                    "skills": {
                        "agent-browser": {
                            "source": "vercel-labs/agent-browser",
                            "sourceType": "github",
                            "sourceUrl": "https://github.com/vercel-labs/agent-browser.git",
                            "skillPath": "skills/agent-browser/SKILL.md",
                            "skillFolderHash": "a" * 40,
                            "installedAt": "2026-09-22T00:00:00.000Z",
                            "updatedAt": "2026-09-22T00:00:00.000Z",
                        }
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )

        result = self.run_install("n\nn\ny\n", path="/usr/bin:/bin")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.npx_log.is_file())
        calls = self.npx_log.read_text(encoding="utf-8").splitlines()
        self.assertTrue(calls[0].startswith("skills add "))
        self.assertEqual(calls[-1], "skills update agent-browser --global --yes")
        self.assertFalse(any("--skill agent-browser" in call for call in calls[:-1]))
        self.assertTrue(skill.is_file())

    def test_install_propagates_skill_failure(self) -> None:
        """Catch a top-level success result after source installation fails."""
        result = self.run_install(
            "n\nn\ny\n",
            path="/usr/bin:/bin",
            extra_env={"FAKE_NPX_EXIT": "9"},
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("source groups failed", result.stderr)
        self.assertTrue(self.npx_log.is_file())

    def test_refuses_untracked_existing_skill_without_deleting_it(self) -> None:
        """Catch overwrite of a user-owned skill without lock provenance."""
        existing_skill = self.home / ".agents/skills/task-manager"
        existing_skill.mkdir(parents=True)
        marker = existing_skill / "owner.txt"
        marker.write_text("user-owned\n", encoding="utf-8")

        result = self.run_install("n\nn\ny\n")

        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(marker.read_text(encoding="utf-8"), "user-owned\n")
        self.assertFalse((existing_skill / "task-manager").exists())

    def test_config_changes_are_previewed_before_decline(self) -> None:
        """Catch an explicit or default preview that omits the diff or writes configs."""
        target = self.home / ".claude/settings.json"
        target.parent.mkdir(parents=True)
        target.write_text('{"permissions":{"allow":["Bash(custom:*)"]}}\n')
        original = target.read_bytes()

        for answer in ("y\nn\nn\n", "\n\nn\n"):
            with self.subTest(answer=answer):
                result = self.run_install(answer)

                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("Bash(custom:*)", result.stdout)
                self.assertIn("--- ", result.stdout)
                self.assertIn("+++ ", result.stdout)
                self.assertEqual(target.read_bytes(), original)
                self.assertFalse((self.home / ".codex/config.toml").exists())

    def test_skipping_preview_still_allows_config_apply(self) -> None:
        """Catch treating a declined preview as declining apply."""
        target = self.home / ".claude/settings.json"
        target.parent.mkdir(parents=True)
        for preview, apply in (("n", "y"), ("No", "yes")):
            with self.subTest(preview=preview, apply=apply):
                target.write_text(
                    '{"custom":true,"permissions":{"allow":["Bash(custom:*)"]}}\n',
                    encoding="utf-8",
                )

                result = self.run_install(f"{preview}\n{apply}\nn\n")

                self.assertEqual(result.returncode, 0, result.stderr)
                config = json.loads(target.read_text(encoding="utf-8"))
                self.assertNotIn("hooks", config)
                self.assertTrue(config["custom"])
                self.assertNotIn("Bash(custom:*)", config["permissions"]["allow"])
                self.assertNotIn("Previewing agent config changes", result.stdout)
                self.assertNotIn("--- ", result.stdout)
                self.assertNotIn("+++ ", result.stdout)
                self.assertFalse(self.npx_log.exists())

    def test_skipping_preview_requires_explicit_config_apply_consent(self) -> None:
        """Catch applying configs on decline, a blank answer, or EOF."""
        target = self.home / ".claude/settings.json"
        target.parent.mkdir(parents=True)
        target.write_text('{"custom":true}\n', encoding="utf-8")
        original = target.read_bytes()

        for answer in ("n\nn\nn\n", "n\n\nn\n", "n\n"):
            with self.subTest(answer=answer):
                result = self.run_install(answer)

                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(target.read_bytes(), original)
                self.assertFalse((self.home / ".codex/config.toml").exists())
                self.assertIn("Skipped agent config sync", result.stdout)
                self.assertNotIn("Previewing agent config changes", result.stdout)
                self.assertFalse(self.npx_log.exists())

    def test_install_skips_preview_and_apply_when_configs_are_unchanged(self) -> None:
        """Catch config prompts consuming the skill answer when nothing changed."""
        first = self.run_install("y\ny\n")
        self.assertEqual(first.returncode, 0, first.stderr)
        before = {
            path: (path.read_bytes(), path.stat().st_mtime_ns)
            for path in (
                self.home / ".claude/settings.json",
                self.home / ".codex/config.toml",
                self.home / ".codex/rules/agent.rules",
                self.home / ".gemini/antigravity-cli/settings.json",
                self.home / ".kimi-code/config.toml",
                self.home / ".config/opencode/cli.json",
                self.home / ".config/opencode/opencode.json",
            )
        }

        second = self.run_install("y\n", path="/usr/bin:/bin")

        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("No config changes needed.", second.stdout)
        self.assertNotIn("Previewing agent config changes", second.stdout)
        self.assertNotIn("Syncing agent configs", second.stdout)
        self.assertNotIn("Skipped agent config sync", second.stdout)
        self.assertNotIn("  unchanged:", second.stdout)
        self.assertIn("Syncing skills", second.stdout)
        self.assertTrue(self.npx_log.is_file())
        self.assertEqual(
            {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in before},
            before,
        )

    def test_preview_error_stops_install_without_applying(self) -> None:
        """Catch treating a malformed config as an unchanged preview."""
        target = self.home / ".claude/settings.json"
        target.parent.mkdir(parents=True)
        target.write_text("{invalid JSON", encoding="utf-8")

        result = self.run_install("y\n")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("invalid JSON", result.stderr)
        self.assertEqual(target.read_text(encoding="utf-8"), "{invalid JSON")
        self.assertNotIn("Syncing agent configs", result.stdout)

    def test_install_colors_status_and_diff_when_forced(self) -> None:
        """Catch a colored diff that is lost when invoked through install.sh."""
        target = self.home / ".claude/settings.json"
        target.parent.mkdir(parents=True)
        target.write_text('{"permissions":{"allow":["Bash(custom:*)"]}}\n')
        original = target.read_bytes()

        result = self.run_install(
            "y\nn\nn\n",
            extra_env={"CLICOLOR_FORCE": "1", "TERM": "xterm"},
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(result.stdout, r"\x1b\[[0-9;]*mPreparing skill directories")
        self.assertRegex(result.stdout, r"\x1b\[[0-9;]*m--- ")
        self.assertRegex(result.stdout, r"\x1b\[[0-9;]*m-.*Bash\(custom:\*\)")
        self.assertEqual(target.read_bytes(), original)

    def test_install_respects_no_color_when_forced(self) -> None:
        """Catch ANSI escapes when NO_COLOR is present."""
        result = self.run_install(
            "n\nn\n",
            extra_env={"CLICOLOR_FORCE": "1", "NO_COLOR": "", "TERM": "xterm"},
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("\x1b[", result.stdout)

    def test_empty_answer_skips_skill_sync(self) -> None:
        """Catch running network installation without an explicit yes."""
        result = self.run_install("n\nn\n\n", path="/usr/bin:/bin")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Skipped skill sync.", result.stdout)
        self.assertFalse(self.npx_log.exists())

    def test_eof_skips_config_sync_without_failing_install(self) -> None:
        result = self.run_install("")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.home / ".claude/settings.json").exists())
        self.assertIn("Skipped agent config sync", result.stdout)

    def test_yes_uses_project_python_when_system_python_is_too_old(self) -> None:
        result = self.run_install("yes\nyes\n", path="/usr/bin:/bin")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.home / ".claude/settings.json").is_file())

    def test_config_check_requires_a_project_python_environment(self) -> None:
        """Catch an obscure failure when neither uv nor the project venv exists."""
        fixture_repo = self.home / "without-env"
        fixture_repo.mkdir()
        fixture_install = fixture_repo / "install.sh"
        shutil.copy2(INSTALL_SCRIPT, fixture_install)

        result = self.run_install(
            "n\ny\n", path="/usr/bin:/bin", script=fixture_install
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Unable to run scripts/sync-configs.py", result.stderr)
        self.assertFalse(self.npx_log.exists())

    def test_yes_prefers_uv_over_a_stale_project_python(self) -> None:
        fixture_repo = self.home / "stale-repo"
        fixture_repo.mkdir()
        fixture_install = fixture_repo / "install.sh"
        shutil.copy2(INSTALL_SCRIPT, fixture_install)

        stale_python = fixture_repo / ".venv/bin/python"
        stale_python.parent.mkdir(parents=True)
        stale_python.write_text(
            "#!/usr/bin/env bash\n"
            'printf called > "$HOME/stale-python-called"\n'
            "exit 42\n",
            encoding="utf-8",
        )
        stale_python.chmod(0o755)

        fake_uv = self.fake_bin / "uv"
        fake_uv.write_text(
            '#!/usr/bin/env bash\nprintf "%s\\n" "$@" >> "$HOME/uv-args"\n',
            encoding="utf-8",
        )
        fake_uv.chmod(0o755)

        result = self.run_install(
            "yes\nyes\nyes\n",
            path="/usr/bin:/bin",
            script=fixture_install,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.home / "stale-python-called").exists())
        self.assertEqual(
            (self.home / "uv-args").read_text(encoding="utf-8").splitlines(),
            [
                "run",
                "--locked",
                "--project",
                str(fixture_repo),
                str(fixture_repo / "scripts/sync-configs.py"),
                "--check",
                "run",
                "--locked",
                "--project",
                str(fixture_repo),
                str(fixture_repo / "scripts/sync-configs.py"),
                "--preview",
                "run",
                "--locked",
                "--project",
                str(fixture_repo),
                str(fixture_repo / "scripts/sync-configs.py"),
                "run",
                "--locked",
                "--project",
                str(fixture_repo),
                str(fixture_repo / "scripts/sync-skills.py"),
                "--update",
                "--apply",
            ],
        )

    def test_repeated_install_does_not_recreate_links_or_configs(self) -> None:
        first = self.run_install("yes\nyes\n")
        self.assertEqual(first.returncode, 0, first.stderr)
        links = self.instruction_symlink_paths()
        configs = [
            self.home / ".claude/settings.json",
            self.home / ".codex/config.toml",
            self.home / ".codex/rules/agent.rules",
            self.home / ".gemini/antigravity-cli/settings.json",
            self.home / ".kimi-code/config.toml",
            self.home / ".config/opencode/cli.json",
            self.home / ".config/opencode/opencode.json",
        ]
        first_link_metadata = {
            path: (path.lstat().st_ino, path.lstat().st_mtime_ns) for path in links
        }
        first_config_metadata = {
            path: (path.stat().st_ino, path.stat().st_mtime_ns) for path in configs
        }

        second = self.run_install("n\n")

        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(
            {path: (path.lstat().st_ino, path.lstat().st_mtime_ns) for path in links},
            first_link_metadata,
        )
        self.assertEqual(
            {path: (path.stat().st_ino, path.stat().st_mtime_ns) for path in configs},
            first_config_metadata,
        )
        self.assertEqual(second.stdout.count("unchanged link"), len(links))


if __name__ == "__main__":
    unittest.main()
