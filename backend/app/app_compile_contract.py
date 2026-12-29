"""Mini-app compile contract shared by the compiler and local validator."""

import hashlib
import json
import os
import signal
from collections.abc import Mapping
from pathlib import Path

# A Rolldown build that outlives this wall limit is stopped, so a runaway or
# hung build cannot hold the shared build lease indefinitely. Machine load
# alone can stretch a correct build a long way: an overloaded 2-vCPU, 1 GB
# instance has turned a sub-second build into more than 30 s. A stop is
# therefore reported as an environment stall, never as a source error. The
# limit covers only Rolldown itself; the lease wait and Git snapshot before
# it are outside, so it bounds rather than guarantees fitting the apply
# tool's 120 s request deadline.
ROLLDOWN_WALL_LIMIT_SECS = 60


class RolldownStalled(RuntimeError):
  """Rolldown did not finish within its wall-time limit and was stopped.

  An environment outcome (an overloaded or memory-starved machine, or a hung
  build), never a verdict on the app source.
  """

  def __init__(self) -> None:
    super().__init__(
      f"The build environment stalled: Rolldown did not finish within "
      f"{ROLLDOWN_WALL_LIMIT_SECS} s and was stopped. The machine is likely "
      "overloaded or short of memory; the app source was not judged. Retry "
      "when the machine is less busy before changing code."
    )

  def detail(self) -> dict[str, str]:
    """The one refusal shape every HTTP caller answers with (status 503)."""
    return {"code": "build_stalled", "message": str(self)}


# The largest compiled module the shell will load: it refuses anything bigger
# (`APP_MODULE_MAX_BYTES` in frontend/src/lib/appModuleBroker.js; keep them
# equal). Enforcing it at compile time fails install, apply and validation
# with a reason instead of installing an app that cannot open.
COMPILED_MODULE_MAX_BYTES = 8 * 1024 * 1024

# Bare imports supported by the platform's self-contained app compiler. These
# packages are resolved from the frontend runtime installation and bundled into
# every app that uses them; an opaque frame must never need a network import.
BUNDLED_RUNTIME_LIBS: tuple[str, ...] = (
  "react",
  "react/jsx-runtime",
  "react-dom",
  "react-dom/client",
  "recharts",
  "date-fns",
  "lucide-react",
  "three",
  "three/addons/*",
  "pdfjs-dist",
  "codemirror",
  "@codemirror/state",
  "@codemirror/view",
  "@codemirror/commands",
  "@codemirror/language",
  "@codemirror/lang-markdown",
  "@lezer/highlight",
  "katex",
  "d3-geo",
  "marked",
  "marked-highlight",
  "highlight.js/*",
  "dompurify",
  "@openai/apps-sdk-ui/components/Icon",
)

COMPILED_RUNTIME_ABI = 1
# Bump this when every installed bundle must be rebuilt for an additive
# compiled-runtime change that remains host-compatible. Keep ABI for actual
# host/runtime incompatibilities: a revision-only rollout is safe while the
# live checkout and backend process briefly run different generations.
COMPILED_RUNTIME_ARTIFACT_REVISION = 13
COMPILED_RUNTIME_GLOBAL = "__mobiusCompiledRuntime"
COMPILED_RUNTIME_BANNER = (
  f"/* mobius-compiled-runtime-abi:{COMPILED_RUNTIME_ABI};"
  f"artifact-revision:{COMPILED_RUNTIME_ARTIFACT_REVISION} */"
)


def app_frame_version(app) -> str:
  """Derive the frame reload key from an App row or its AppOut projection.

  A frame runs one content-addressed bundle (its file name carries the
  SHA-256, and the compile banner carries the runtime revision), initialized
  with the accepted runtime declarations and published asset tree, and bound
  to one storage generation.
  Ordinary row writes such as a pin, rename, icon, or permission change touch
  none of these, so the shell keeps the running frame and the app keeps its
  place. The published tree revision includes /app-assets: static-app updates
  must reload even when their wrapper bundle stays unchanged. The raw nonce is
  not exposed by this key (app-scoped JWTs separately carry it as app_nonce).
  """
  runtime = (
    app.capability_contract.get("runtime")
    if isinstance(app.capability_contract, Mapping) else None
  )
  # Granted outside sites live in the frame's own policy, so an owner's answer
  # that grants or withdraws them must reload the frame, not reuse it.
  from app.app_consent import granted_direct_origins

  direct = list(granted_direct_origins(app))
  identity = json.dumps(
    [
      Path(app.compiled_path or "").name, runtime or {}, app.token_nonce or "",
      app.runtime_revision or "", *([direct] if direct else []),
    ],
    sort_keys=True,
    separators=(",", ":"),
  )
  return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:20]


def app_storage_generation(token_nonce: str | None) -> str:
  """Non-secret installation identity for binding saved client-side state."""
  return hashlib.sha256((token_nonce or "").encode("utf-8")).hexdigest()[:20]


def runtime_inject_path() -> Path:
  return Path(__file__).with_name("app_runtime_inject.js")


def runtime_node_path() -> Path:
  configured = os.environ.get("MOBIUS_APP_NODE_PATH")
  if configured:
    return Path(configured)
  candidates = [
    Path("/app/shell-src/node_modules"),
    Path(__file__).resolve().parents[2] / "frontend" / "node_modules",
  ]
  # A tree qualifies only if it holds the bundler itself: the baked image's
  # tree can predate a dependency (it exists but cannot compile), while the
  # live platform clone's tree tracks the current lockfile. Preferring
  # bare existence turned every app compile into a hard failure there.
  return next(
    (path for path in candidates if (path / "rolldown").is_dir()),
    next((path for path in candidates if path.is_dir()), candidates[-1]),
  )


def mobius_runtime_path() -> Path:
  """Locate the frame runtime the compiler embeds into every app bundle.

  The live platform clone wins. The baked copy is an image floor for a broken
  or absent clone, and preferring it silently pins compiled apps to the runtime
  that shipped with the image: source rebuilds can look healthy while every
  app keeps executing an older capability contract.
  """
  candidates = [
    Path(__file__).resolve().parents[2] / "frontend" / "public" / "mobius-runtime.js",
    Path("/app/shell-src/public/mobius-runtime.js"),
  ]
  return next((path for path in candidates if path.is_file()), candidates[-1])


def mobius_ui_path() -> Path:
  """Locate the UI Kit apps import as ``@mobius/ui``.

  Built from frontend/src/appkit/ by scripts/build-runtime.mjs and checked in
  beside the frame runtime, with the same live-clone-first rule: a kit fix
  reaches every app at its next compile (and at the boot-time rebuild a
  revision bump triggers), not only after a new image.
  """
  candidates = [
    Path(__file__).resolve().parents[2] / "frontend" / "public" / "mobius-ui.js",
    Path("/app/shell-src/public/mobius-ui.js"),
  ]
  return next((path for path in candidates if path.is_file()), candidates[-1])


def _package_root(specifier: str) -> str:
  """Return the package root for a supported bare import or subpath."""
  clean = specifier.removesuffix("/*")
  if clean.startswith("@"):
    return "/".join(clean.split("/")[:2])
  return clean.split("/", 1)[0]


def memory_graph_path() -> Path:
  """Locate the graph apps import as ``@mobius/memory-graph``.

  It is the shell's own source, so projects and the apps that draw memory
  notes share one graph. The live platform clone wins, as for the runtime.
  """
  candidates = [
    Path(__file__).resolve().parents[2] / "frontend" / "src" / "memoryGraph",
    Path("/app/shell-src/src/memoryGraph"),
  ]
  return next((path for path in candidates if path.is_dir()), candidates[-1])


def runtime_library_aliases() -> tuple[tuple[str, Path], ...]:
  """Pin supported bare imports to one physical runtime package copy.

  Rolldown normally resolves an app entry's imports relative to that app. A
  gitignored development ``node_modules/react`` beside an app could therefore
  be bundled alongside the platform React used by ``app_runtime_inject.js``.
  React then sees two dispatchers and every hook fails at first render.
  Package-root aliases apply to the root and its subpaths (for example
  ``react/jsx-runtime``), keeping each supported library singular.

  Three's documented ``three/addons/*`` export is backed by the physical
  ``examples/jsm`` directory rather than an ``addons`` directory. Once the
  package root is replaced with an absolute alias, Rolldown no longer consults
  Three's package exports for that subpath. Pin the public addons spelling to
  its runtime-owned physical directory before adding the package roots.

  Marked's ``browser`` field points at a UMD build that does not preserve its
  documented named ESM export through this absolute-directory resolution.
  Pin the public root spelling to the ESM entry instead; app source keeps using
  the package's public import rather than a private file path.
  """
  node_path = runtime_node_path()
  roots = sorted({_package_root(specifier) for specifier in BUNDLED_RUNTIME_LIBS})
  overrides = (
    (
      "@openai/apps-sdk-ui/components/Icon",
      node_path / "@openai" / "apps-sdk-ui" / "dist" / "es"
      / "components" / "Icon" / "index.js",
    ),
    ("three/addons", node_path / "three" / "examples" / "jsm"),
    # Marked's browser field is a UMD build. Point the public root import at
    # its ESM entry so `import { marked } from "marked"` keeps the documented
    # named export inside mini-app bundles.
    ("marked", node_path / "marked" / "lib" / "marked.esm.js"),
    ("@mobius/memory-graph", memory_graph_path() / "index.js"),
  )
  overridden = {specifier for specifier, _path in overrides}
  return overrides + tuple(
    (root, node_path / root) for root in roots if root not in overridden
  )


NO_DEFAULT_EXPORT_ERROR = (
  "JSX source has no default export — mini-apps must export a default React "
  "component. Add `export default function MyApp(...)`, `export default "
  "ComponentName`, or an equivalent default re-export."
)
CSS_IMPORT_ERROR = (
  "CSS imports are not supported by the single-module mini-app runtime. "
  "Export CSS from a JavaScript module as a string, or serve a complete static "
  "site through `static_assets`."
)


OUTSIDE_IMPORT_ERROR = (
  "Mini-app source can import only files inside its own app folder and the "
  "supported runtime libraries."
)


def rolldown_runner_path() -> Path:
  return Path(__file__).with_name("rolldown_compile.mjs")


# The parts of Möbius an app draws share the shell's own copies of these, from
# ``globalThis.__mobiusPage`` (frontend/src/lib/pageCode.js; keep equal).
PAGE_HOST_MODULES = (
  "react", "react/jsx-runtime", "react-dom", "react-dom/client", "mobius/page",
)


def rolldown_command(
  entry: str | Path,
  output: str | Path,
  *,
  report: str | Path,
  source_root: str | Path,
  page_parts: Mapping[str, str] | None = None,
) -> list[str]:
  """Return the canonical production/preflight Rolldown adapter argv.

  ``page_parts`` (part name -> its file under ``source_root``) builds
  the script the shell's page runs instead of the app's own module; ``entry``
  is then unused.

  ``source_root`` is the app's own source tree. The adapter refuses to read
  any module outside it and the platform runtime packages, so a package or
  project cannot inline files the server can read into its bundle.
  """
  aliases = [
    ("mobius-runtime", str(mobius_runtime_path())),
    ("@mobius/ui", str(mobius_ui_path())),
    *((specifier, str(path)) for specifier, path in runtime_library_aliases()),
  ]
  if page_parts is not None:
    # The page has no window.mobius, and must not carry a second React.
    host = {"mobius-runtime", *PAGE_HOST_MODULES}
    aliases = [alias for alias in aliases if alias[0] not in host]
  config = {
    "entry": str(entry),
    "output": str(output),
    "report": str(report),
    "sourceRoot": str(source_root),
    "nodeModules": str(runtime_node_path()),
    "memoryGraph": str(memory_graph_path()),
    "mobiusRuntime": str(mobius_runtime_path()),
    "mobiusUi": str(mobius_ui_path()),
    "runtimeInject": str(runtime_inject_path()),
    "banner": COMPILED_RUNTIME_BANNER,
    "aliases": aliases,
    "cssImportError": CSS_IMPORT_ERROR,
    "outsideImportError": OUTSIDE_IMPORT_ERROR,
  }
  if page_parts is not None:
    config["page"] = {
      "parts": dict(page_parts), "hostModules": list(PAGE_HOST_MODULES),
    }
  return [
    "node",
    str(rolldown_runner_path()),
    json.dumps(config, separators=(",", ":")),
  ]


def compile_failure_detail(returncode: int, stderr: bytes) -> str:
  """Rolldown's own error text, or an honest account of a silent kill.

  A signal-killed compiler (negative returncode) usually exits with empty
  stderr, and SIGKILL here is almost always the container's memory limit —
  without naming that, the failure reads as broken JSX and costs a debug
  detour through valid source.
  """
  detail = stderr.decode()
  if returncode >= 0 or detail.strip():
    return detail
  try:
    signal_name = signal.Signals(-returncode).name
  except ValueError:
    signal_name = f"signal {-returncode}"
  suffix = (
    " — with this signal that almost always means the container ran out of"
    " memory. Finish or stop memory-heavy work (builds, test suites, browser"
    " sessions), then retry."
    if signal_name == "SIGKILL"
    else "."
  )
  return (
    f"The compiler produced no error output: it was killed by {signal_name}"
    f"{suffix}"
  )


def rolldown_report_contract_error(report: Mapping, *, page: bool = False) -> str | None:
  """Return the first compile-contract error in Rolldown's report, if any.
  A ``page`` script exports nothing; an app's own module must have a default.

  Rolldown's generated chunks, rather than a source regex, are authoritative.
  This recognizes default re-exports and cannot be fooled by comments or string
  literals. The adapter also reports every emitted asset/import so the opaque
  frame's one-module contract stays explicit. Absolute web imports remain a
  documented escape hatch for online-only apps; source validation warns about
  those separately.
  """
  outputs = report.get("outputs")
  if not isinstance(outputs, list):
    return "Rolldown did not describe any outputs"
  entry_outputs = [
    details for details in outputs
    if isinstance(details, Mapping) and details.get("isEntry")
  ]
  if not entry_outputs:
    return "Rolldown did not describe the entry output"
  assets = [
    details for details in outputs
    if isinstance(details, Mapping) and details.get("type") == "asset"
  ]
  if any(
    str(details.get("fileName", "")).endswith(".css")
    for details in assets
  ):
    return CSS_IMPORT_ERROR
  if assets:
    return "Mini-app bundles cannot emit additional asset files."
  if len(entry_outputs) != 1:
    return "Mini-app bundles must contain exactly one entry module."
  if len(outputs) != 1:
    return "Mini-app bundles must contain exactly one output module."
  entry_output = entry_outputs[0]
  imports = entry_output.get("imports") or []
  dynamic_imports = entry_output.get("dynamicImports") or []
  if not isinstance(imports, list) or not isinstance(dynamic_imports, list):
    return "Rolldown reported malformed module imports."
  if any(
    not isinstance(specifier, str)
    or not specifier.startswith(("http://", "https://"))
    for specifier in [*imports, *dynamic_imports]
  ):
    return "Mini-app bundles cannot contain external module imports."
  if not page and not any(
    "default" in (details.get("exports") or []) for details in entry_outputs
  ):
    return NO_DEFAULT_EXPORT_ERROR
  size = entry_output.get("bytes")
  if not isinstance(size, int):
    return "Rolldown did not report the entry module size."
  if size > COMPILED_MODULE_MAX_BYTES:
    return (
      f"The compiled app is {size} bytes, more than the "
      f"{COMPILED_MODULE_MAX_BYTES // (1024 * 1024)} MiB the shell can load. "
      "Serve large data through `static_assets` and fetch it at runtime "
      "instead of importing it."
    )
  return None
