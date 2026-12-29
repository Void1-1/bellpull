"""What a pull request can change that a maintainer may want to know about.

These are the rules every repository starts with.
Its settings can change the level of each, turn it off, and add rules of its own (see config.py).
"""

from __future__ import annotations

import glob
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Callable

CLOSE, FLAG, OFF = "close", "flag", "off"


@lru_cache(maxsize=None)
def _glob(pattern: str) -> re.Pattern[str]:
    return re.compile(glob.translate(pattern, recursive=True, include_hidden=True, seps="/"))


@dataclass(frozen=True)
class Paths:
    """Glob patterns for paths from the root of the repository, where `**` is any number of folders"""

    patterns: tuple[str, ...] = ()

    def match(self, path: str) -> bool:
        return any(_glob(pattern).match(path) for pattern in self.patterns)


@dataclass(frozen=True)
class Kinds:
    """Which files are test data or docs"""

    fixtures: Paths = Paths(("**/fixtures/**", "**/testdata/**"))
    docs: Paths = Paths(("**/*.md", "**/*.mdx", "**/*.rst", "docs/**"))

    def fixture(self, path: str) -> bool:
        return self.fixtures.match(path)

    def soft(self, path: str) -> bool:
        """Text that people read, or that tests do, rather than code"""
        return self.fixture(path) or self.docs.match(path) or path.endswith((".xcstrings", ".resw", ".strings"))

    def code(self, path: str) -> bool:
        return not self.fixture(path) and not self.docs.match(path) and not path.endswith(".svg")


@dataclass(frozen=True)
class PathRule:
    """`reason` completes the sentence "`the/file` ..." in the comment, as it does in LineRule"""

    key: str
    level: str
    match: Callable[[str], object]
    reason: str


@dataclass(frozen=True)
class LineRule:
    key: str
    level: str
    pattern: re.Pattern[str]
    reason: str
    applies: Callable[[str, Kinds], bool] = lambda path, kinds: True


EXECUTABLE = re.compile(
    r"\.(exe|dll|so|dylib|pyd|pyc|pyo|whl|egg|jar|class|war|msi|msix|appx|pkg|dmg|deb|rpm|apk|ipa"
    r"|zip|7z|rar|tar|gz|tgz|bz2|xz|zst|node|scr)$",
    re.IGNORECASE,
)
ASSET = re.compile(r"\.(png|jpe?g|gif|webp|ico|icns|pdf|ttf|otf|woff2?)$", re.IGNORECASE)

PATH_RULES: tuple[PathRule, ...] = (
    PathRule("workflow", CLOSE, re.compile(r"^\.github/(workflows|actions)/").search,
             "changes a GitHub Actions workflow, which runs with the repository's token once merged"),
    PathRule("bellpull", CLOSE, re.compile(r"^\.github/bellpull(\.ya?ml$|/)").search,
             "changes the settings of this check itself"),
    PathRule("codeowners", CLOSE, re.compile(r"^(\.github/|docs/)?CODEOWNERS$").search, "changes who reviews what"),
    PathRule("pth", CLOSE, re.compile(r"\.pth$").search, "is a .pth file, which Python runs at startup"),
    PathRule("automation", FLAG, re.compile(
        r"^(\.github/(dependabot|labeler|release|settings)\.ya?ml|(\.github/)?(\.renovaterc|renovate)(\.json5?)?)$"
    ).search, "changes repository automation"),
    PathRule("submodule", FLAG, re.compile(r"^\.gitmodules$").search, "adds or changes a submodule"),
    PathRule("packaging", FLAG, re.compile(
        r"(^|/)(pyproject\.toml|requirements[^/]*\.txt|package\.json|Cargo\.toml|go\.mod|Gemfile|composer\.json"
        r"|pom\.xml|(build|settings)\.gradle(\.kts)?|Package\.swift|Podfile|Directory\.Packages\.props)$"
    ).search, "changes packaging or dependencies"),
    PathRule("startup", FLAG, re.compile(
        r"(^|/)(setup\.py|setup\.cfg|sitecustomize\.py|usercustomize\.py|build\.rs|\.cargo/config(\.toml)?"
        r"|\.npmrc|\.yarnrc(\.yml)?|\.pnpmfile\.c?js|binding\.gyp|gradle-wrapper\.properties)$"
    ).search, "is a file that runs, or decides what runs, at install, build, or startup"),
)

_DOWNLOAD = r"\b(iwr|irm|Invoke-WebRequest|Invoke-RestMethod|DownloadString)\b"
_RUN = r"\b(iex|Invoke-Expression)\b"
LINE_RULES: tuple[LineRule, ...] = (
    LineRule("bidi", CLOSE, re.compile("[\u202a-\u202e\u2066-\u2069]"),
             "adds invisible bidirectional-text characters, which make code display differently from how it runs"),
    LineRule("pipe-to-shell", CLOSE, re.compile(
        rf"\b(curl|wget)\b[^\n|]*\|\s*(sudo\s+)?(ba|z|da|k)?sh\b|{_DOWNLOAD}.*{_RUN}|{_RUN}.*{_DOWNLOAD}",
        re.IGNORECASE), "downloads something and runs it as a script"),
    LineRule("decode-exec", CLOSE, re.compile(
        r"\b(exec|eval)\s*\(.*\b(b64decode|b32decode|a85decode|decodebytes|unhexlify|fromhex|decompress"
        r"|marshal\.loads|codecs\.decode|atob)\b"
        r"|\bbase64\s+(-d|--decode)\b.*\|\s*(ba|z|da)?sh\b"
        rf"|\bFromBase64String\b.*{_RUN}", re.IGNORECASE), "decodes data and runs it as code"),
    LineRule("credentials", FLAG, re.compile(
        r"[/\\]\.ssh[/\\]|\bid_(rsa|ecdsa|ed25519)\b|\.aws[/\\]credentials|\.netrc\b|\.pypirc\b"
        r"|\.git-credentials\b|\.docker[/\\]config\.json|\bACTIONS_(RUNTIME_TOKEN|ID_TOKEN_REQUEST_\w+)\b"
        r"|toJSON\(\s*secrets\s*\)|\bwallet\.dat\b"), "reads a credential file or the Actions token",
             applies=lambda path, kinds: not kinds.fixture(path)),
    LineRule("blob", FLAG, re.compile(r"[A-Za-z0-9+/]{400,}={0,2}|\b[0-9a-fA-F]{400,}\b"),
             "adds a long encoded blob to code", applies=lambda path, kinds: kinds.code(path)),
    LineRule("build-script", FLAG, re.compile(r"\bshellScript\s*=|<Exec\b"),
             "adds a command that runs while the app builds",
             applies=lambda path, kinds: path.endswith((".pbxproj", ".csproj", ".props", ".targets"))),
    LineRule("install-script", FLAG, re.compile(r'"((pre|post)?install|prepare)"\s*:'),
             "adds a command that npm runs at install",
             applies=lambda path, kinds: path.rsplit("/", 1)[-1] == "package.json"),
    # Off unless a repository turns it on: many projects use one of these openly
    LineRule("telemetry", OFF, re.compile(
        r"\b(sentry[_-]sdk|posthog|mixpanel|amplitude|google-analytics|googletagmanager|bugsnag|rollbar"
        r"|appcenter|firebase|datadog|newrelic)\b", re.IGNORECASE),
             "names an analytics or crash-reporting service", applies=lambda path, kinds: kinds.code(path)),
)
