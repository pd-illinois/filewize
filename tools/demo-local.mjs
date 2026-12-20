import { mkdir, access, readFile } from "node:fs/promises";
import { createServer } from "node:net";
import { join, resolve } from "node:path";
import { spawn } from "node:child_process";
import EmbeddedPostgres from "embedded-postgres";

const adminPassword = process.env.FILEWIZE_DEMO_ADMIN_PASSWORD;
const appPassword = process.env.FILEWIZE_DEMO_APP_PASSWORD;
if (![adminPassword, appPassword].every((value) => /^[a-f0-9]{64}$/.test(value ?? ""))) {
  throw new Error("Run tools\\start-demo.ps1; encrypted local credentials are missing or invalid.");
}
const redact = (value) => String(value).replaceAll(adminPassword, "[redacted]").replaceAll(appPassword, "[redacted]");
for (const port of [55432, 8000, 5173]) {
  const probe = createServer();
  await new Promise((resolve, reject) => {
    probe.once("error", () => reject(new Error(`Port ${port} is already in use; no existing service is adopted or stopped.`)));
    probe.listen(port, "127.0.0.1", resolve);
  });
  await new Promise((resolve) => probe.close(resolve));
}
const directory = resolve(".local", "postgres-demo");
await mkdir(directory, { recursive: true });
const postgres = new EmbeddedPostgres({
  databaseDir: directory, port: 55432, user: "filewize_demo_admin", password: adminPassword,
  persistent: true, authMethod: "scram-sha-256", postgresFlags: ["-h", "127.0.0.1"],
  onLog: () => {}, onError: (message) => console.error(redact(message)),
});
const python = join(".venv", "Scripts", "python.exe");
const base = { ...process.env };
delete base.FILEWIZE_DEMO_ADMIN_PASSWORD;
delete base.FILEWIZE_DEMO_APP_PASSWORD;
const parameters = JSON.parse(await readFile(".azure\\examiner.parameters.json", "utf8"));
Object.assign(base, parameters.parameters.exchangeSettings.value);
base.FILEWIZE_BLOB_ACCOUNT_URL ??= base.FILEWIZE_EXCHANGE_ACCOUNT_URL;
base.FILEWIZE_QUARANTINE_CONTAINER ??= "quarantine";
base.FILEWIZE_WORKFORCE_CLIENT_ID ??= parameters.parameters.workforceApiClientId.value;
try {
  const documentSettings = JSON.parse(await readFile(".azure\\document-intelligence.json", "utf8"));
  base.FILEWIZE_DOCUMENT_INTELLIGENCE_ENDPOINT ??= documentSettings.endpoint;
} catch (error) {
  if (error.code !== "ENOENT") throw error;
}
base.FILEWIZE_DATABASE_URL = `postgresql://filewize_demo_app:${appPassword}@127.0.0.1:55432/filewize_demo`;
const children = [];
let stopping = false;
let started = false;
let finish;
const finished = new Promise((resolve) => { finish = resolve; });
async function stop() {
  if (stopping) return;
  stopping = true;
  for (const child of children) child.kill();
  if (started) await postgres.stop();
  finish();
}
process.once("SIGINT", () => { stop().catch((error) => { console.error(redact(error)); process.exitCode = 1; finish(); }); });
process.once("SIGTERM", () => { stop().catch((error) => { console.error(redact(error)); process.exitCode = 1; finish(); }); });
function launch(command, args, env = base) {
  const child = spawn(command, args, { env, stdio: ["ignore", "pipe", "pipe"] });
  children.push(child);
  child.stdout.on("data", (data) => process.stdout.write(redact(data)));
  child.stderr.on("data", (data) => process.stderr.write(redact(data)));
  return child;
}
function completed(child) {
  return new Promise((resolve, reject) => {
    child.once("error", reject);
    child.once("exit", (code) => code === 0 ? resolve() : reject(new Error(`Child process failed with exit ${code}.`)));
  });
}
try {
  try { await access(join(directory, "PG_VERSION")); } catch (error) {
    if (error.code !== "ENOENT") throw error;
    await postgres.initialise();
  }
  await postgres.start();
  started = true;
  const admin = postgres.getPgClient("postgres", "127.0.0.1");
  await admin.connect();
  try {
    if (!(await admin.query("SELECT 1 FROM pg_database WHERE datname='filewize_demo'")).rowCount) {
      await postgres.createDatabase("filewize_demo");
    }
    if (!(await admin.query("SELECT 1 FROM pg_roles WHERE rolname='filewize_demo_app'")).rowCount) {
      await admin.query(`CREATE ROLE filewize_demo_app LOGIN PASSWORD '${appPassword}' NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS`);
    }
    const role = (await admin.query("SELECT rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls FROM pg_roles WHERE rolname='filewize_demo_app'")).rows[0];
    if (Object.values(role).some(Boolean)) throw new Error("Application role is not least privilege; no application started.");
  } finally { await admin.end(); }
  await completed(launch(python, ["-m", "filewize.cli", "migrate"], {
    ...base, FILEWIZE_DATABASE_URL: `postgresql://filewize_demo_admin:${adminPassword}@127.0.0.1:55432/filewize_demo`,
  }));
  const grant = postgres.getPgClient("filewize_demo", "127.0.0.1");
  await grant.connect();
  try {
    await grant.query("REVOKE CREATE ON SCHEMA public FROM PUBLIC; GRANT CONNECT ON DATABASE filewize_demo TO filewize_demo_app; GRANT USAGE ON SCHEMA public TO filewize_demo_app; GRANT SELECT,INSERT,UPDATE,DELETE ON ALL TABLES IN SCHEMA public TO filewize_demo_app; REVOKE INSERT,UPDATE,DELETE ON schema_migrations,examiner_roster FROM filewize_demo_app; GRANT USAGE,SELECT ON ALL SEQUENCES IN SCHEMA public TO filewize_demo_app");
  } finally { await grant.end(); }
  await completed(launch(python, ["-m", "filewize.cli", "sync-examiners"], {
    ...base, FILEWIZE_DATABASE_URL: `postgresql://filewize_demo_admin:${adminPassword}@127.0.0.1:55432/filewize_demo`,
  }));
  const components = [
    [python, ["-m", "filewize.cli", "serve"]],
    [process.execPath, [join("node_modules", "vite", "bin", "vite.js"), join("apps", "portal"), "--host", "localhost", "--port", "5173", "--strictPort"]],
  ];
  if (!process.argv.includes("--no-exchange")) components.push([python, ["-m", "filewize.cli", "exchange", "--watch"]]);
  if (!process.argv.includes("--no-exchange") && base.FILEWIZE_EXAMINER_NOTIFICATION_QUEUE) {
    components.push([python, ["-m", "filewize.cli", "examiner-publish", "--watch"]]);
  }
  for (const [command, args] of components) {
    const child = launch(command, args);
    child.once("error", (error) => { console.error(redact(error)); process.exitCode = 1; stop().catch(console.error); });
    child.once("exit", (code) => {
      if (!stopping) { console.error(`Demo component exited (${code}); stopping only owned processes.`); process.exitCode = 1; stop().catch(console.error); }
    });
  }
  console.log("Synthetic local authority/portal started; PostgreSQL is persistent and loopback-only.");
  console.log(process.argv.includes("--no-exchange") ? "Exchange is deliberately stopped: filings remain pending. Run start-demo.ps1 -ExchangeOnly separately." : "Exchange process started; transport/business acknowledgment is not inferred.");
  console.log("Taxpayer: http://localhost:5173 | API: http://127.0.0.1:8000 | Ctrl+C stops owned processes, retaining fabricated data.");
  console.log("Use the current taxpayer in README after enrollment/licensing is ready; never share credentials. This does not run agents locally.");
  await finished;
} catch (error) {
  console.error(redact(error));
  process.exitCode = 1;
} finally {
  await stop();
}
