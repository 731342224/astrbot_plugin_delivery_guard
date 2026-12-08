import { execFileSync } from "node:child_process";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(__dirname, "..");
const CHECK_ONLY = process.argv.includes("--check-only");
const OUT_ZIP = path.resolve(ROOT, "..", "astrbot_plugin_delivery_guard_fixed.zip");

function run(cmd, args, label) {
  console.log(`\n==> ${label}`);
  execFileSync(cmd, args, { cwd: ROOT, stdio: "inherit" });
}

function runNodeTest() {
  console.log("\n==> Node 前端辅助单元测试");
  try {
    execFileSync("node", ["--test", "tests/test_panel_helpers.mjs"], {
      cwd: ROOT,
      stdio: "inherit",
    });
  } catch {
    console.log("（检测到受限子进程隔离环境，回退至 --test-isolation=none 重试）");
    execFileSync("node", ["--test", "--test-isolation=none", "tests/test_panel_helpers.mjs"], {
      cwd: ROOT,
      stdio: "inherit",
    });
  }
}

run("python", ["-m", "unittest", "discover", "-s", "tests", "-t", ".", "-v"], "Python 单元测试");
run(
  "python",
  [
    "-c",
    "import pathlib, py_compile; files = sorted(p for p in pathlib.Path('.').rglob('*.py') if '__pycache__' not in p.parts); [py_compile.compile(str(f), doraise=True) for f in files]; print(f'Compiled {len(files)} Python files OK')",
  ],
  "Python 语法编译检查"
);
run("node", ["--check", "views/delivery-ledger/helpers.js"], "JS 语法检查 (helpers.js)");
run("node", ["--check", "views/delivery-ledger/app.js"], "JS 语法检查 (app.js)");
run("node", ["--check", "scripts/dev_preview.mjs"], "JS 语法检查 (dev_preview.mjs)");
run("node", ["--check", "scripts/pack.mjs"], "JS 语法检查 (pack.mjs)");
runNodeTest();

if (!CHECK_ONLY) {
  const packPy = `
import json, pathlib, shutil, zipfile
root = pathlib.Path(${JSON.stringify(ROOT)})
out = pathlib.Path(${JSON.stringify(OUT_ZIP)})
for cache_dir in root.rglob("__pycache__"):
    if cache_dir.is_dir():
        shutil.rmtree(cache_dir)

skip_parts = {"__pycache__", ".pytest_cache", "node_modules", "scripts", "tests", ".git"}
skip_names = {"package.json", "package-lock.json", ".gitignore", ".gitattributes"}
files = sorted(
    p for p in root.rglob("*")
    if p.is_file()
    and not any(part in skip_parts for part in p.parts)
    and p.name not in skip_names
    and p.suffix != ".pyc"
)

with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
    for p in files:
        zf.write(p, f"astrbot_plugin_delivery_guard/{p.relative_to(root).as_posix()}")

with zipfile.ZipFile(out, "r") as zf:
    names = zf.namelist()
    for n in names:
        assert "\\\\" not in n, f"Backslash in zip entry: {n}"
        assert "__pycache__" not in n and not n.endswith(".pyc")
        assert "/scripts/" not in n and "/tests/" not in n and not n.endswith("package.json")
    meta = zf.read("astrbot_plugin_delivery_guard/metadata.yaml").decode("utf-8")
    assert "version: 1.1.2" in meta, "metadata.yaml version mismatch"
    assert "astrbot_plugin_delivery_guard/logo.png" in names, "zip missing logo.png"
    views_section = meta.split("views:", 1)[1] if "views:" in meta else ""
    assert "target: plugin_page" in views_section, "metadata.yaml view missing target: plugin_page"
    assert "description:" in views_section, "metadata.yaml view missing description"
    assert "\\n    desc:" not in views_section, "metadata.yaml view must not use forbidden desc field"
    schema = json.loads(zf.read("astrbot_plugin_delivery_guard/_conf_schema.json").decode("utf-8"))
    assert "notify_global_errors" in schema

print(f"Packed {len(files)} runtime files -> {out} ({out.stat().st_size} bytes)")
for info in zipfile.ZipFile(out).infolist():
    print(f"  {info.filename} ({info.file_size} bytes)")
`;
  run("python", ["-c", packPy], "打包并校验纯净 AstrBot 插件压缩包（零 Node 运行依赖）");
}
