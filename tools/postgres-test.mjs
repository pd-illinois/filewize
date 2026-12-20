import { randomBytes } from "node:crypto";
import { mkdir, mkdtemp } from "node:fs/promises";
import { createServer } from "node:net";
import { join, resolve } from "node:path";
import { spawn } from "node:child_process";
import EmbeddedPostgres from "embedded-postgres";

await mkdir(".local", { recursive: true });
const databaseDir = await mkdtemp(resolve(".local", "postgres-test-"));
const probe = createServer();
await new Promise((resolve, reject) => {
  probe.once("error", reject);
  probe.listen(0, "127.0.0.1", resolve);
});
const port = probe.address().port;
await new Promise((resolve) => probe.close(resolve));
const password = randomBytes(24).toString("hex");
const postgres = new EmbeddedPostgres({
  databaseDir, port, user: "postgres", password, persistent: false,
  authMethod: "scram-sha-256",
  postgresFlags: ["-h", "127.0.0.1"],
  onLog: () => {},
  onError: (message) => console.error(String(message).replaceAll(password, "[redacted]")),
});

try {
  await postgres.initialise();
  await postgres.start();
  await postgres.createDatabase("filewize_test");
  const python = process.env.FILEWIZE_TEST_PYTHON || join(
    ".venv", process.platform === "win32" ? "Scripts" : "bin",
    process.platform === "win32" ? "python.exe" : "python",
  );
  const code = await new Promise((resolve, reject) => {
    const child = spawn(python, ["-m", "pytest", "-q", ...process.argv.slice(2)], {
      stdio: "inherit",
      env: {
        ...process.env,
        FILEWIZE_TEST_DATABASE_URL:
          `postgresql://postgres:${password}@127.0.0.1:${port}/filewize_test`,
      },
    });
    child.once("error", reject);
    child.once("exit", resolve);
  });
  process.exitCode = code ?? 1;
} finally {
  await postgres.stop();
}
