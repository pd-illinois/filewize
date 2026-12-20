// Fetches the gated Azure AI Vision Face liveness web SDK into gitignored portal paths.
// The packages are not on public npm and their redistribution terms are unclear, so
// they are never committed. Requires `az login` as a principal holding a Cognitive
// Services Face role on the Face resource. Re-run before every portal image build.
import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync, cpSync, existsSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const root = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const publicDir = join(root, "apps", "portal", "public");
const faceEndpoint = (process.env.FILEWIZE_FACE_ENDPOINT ?? "https://filewize-faceinst.cognitiveservices.azure.com").replace(/\/$/, "");
const feed = "https://pkgs.dev.azure.com/msface/SDK/_packaging/AzureAIVision/npm/registry/";
const isWindows = process.platform === "win32";

const packages = [
  {
    name: "@azure/ai-vision-face-ui",
    version: "1.6.0",
    integrity: "sha512-dD/JbmH3p/dBUT9Khz0IoIX20sEXmLReFgRBBqaihMx+FvF8uh7fcUap5/pYow9as3fVKsHYL60yFDlUdIlVww==",
  },
  {
    name: "@azure-ai-vision-face/ui-assets",
    version: "1.6.0",
    integrity: "sha512-AK2oSdkNK9wL8EcCsPXnew4fkglTc3tAZ9ofUBWRV2FLdwE//OWfORsr5KuLHFUPa7N1sv5jiBCqSEK0jOemwA==",
  },
];

function run(command, args, options = {}) {
  return execFileSync(command, args, { encoding: "utf8", shell: isWindows, ...options });
}

async function clientAssetsPassword() {
  const aad = run("az", ["account", "get-access-token", "--resource", "https://cognitiveservices.azure.com", "--query", "accessToken", "-o", "tsv"]).trim();
  const response = await fetch(`${faceEndpoint}/face/v1.3-preview.1/settings/getClientAssetsAccessToken`, {
    headers: { Authorization: `Bearer ${aad}` },
  });
  if (!response.ok) throw new Error(`Client-assets token request failed with HTTP ${response.status}`);
  const { base64AccessToken } = await response.json();
  if (!base64AccessToken) throw new Error("Client-assets token response had no base64AccessToken");
  return base64AccessToken;
}

function npmrc(password) {
  const scope = feed.replace(/^https:/, "").replace(/registry\/$/, "");
  return [
    `registry=${feed}`,
    "always-auth=true",
    ...[`${scope}registry/`, scope].flatMap((prefix) => [
      `${prefix}:username=msface`,
      `${prefix}:_password=${password}`,
      `${prefix}:email=noreply@example.invalid`,
    ]),
    "",
  ].join("\n");
}

const work = mkdtempSync(join(tmpdir(), "face-sdk-"));
try {
  const userconfig = join(work, ".npmrc");
  writeFileSync(userconfig, npmrc(await clientAssetsPassword()), { mode: 0o600 });

  const extracted = {};
  for (const pkg of packages) {
    const dest = join(work, pkg.name.replace(/[@/]/g, "_"));
    mkdirSync(dest);
    const tarball = run("npm", ["pack", `${pkg.name}@${pkg.version}`, "--userconfig", userconfig, "--pack-destination", dest, "--silent"]).trim().split(/\r?\n/).pop();
    const file = join(dest, tarball);
    const digest = `sha512-${createHash("sha512").update(readFileSync(file)).digest("base64")}`;
    if (digest !== pkg.integrity) throw new Error(`Integrity mismatch for ${pkg.name}@${pkg.version}; refusing to install it`);
    run("tar", ["-xzf", file, "-C", dest]);
    extracted[pkg.name] = join(dest, "package");
  }

  const sdkOut = join(publicDir, "face-sdk");
  const assetsOut = join(publicDir, "facelivenessdetector-assets");
  rmSync(sdkOut, { recursive: true, force: true });
  rmSync(assetsOut, { recursive: true, force: true });
  mkdirSync(sdkOut, { recursive: true });

  const uiDir = extracted["@azure/ai-vision-face-ui"];
  const sdkFile = join(uiDir, "FaceLivenessDetector.js");
  if (!existsSync(sdkFile)) throw new Error("FaceLivenessDetector.js not found in the SDK package");
  cpSync(sdkFile, join(sdkOut, "FaceLivenessDetector.js"));

  const assetsSource = join(extracted["@azure-ai-vision-face/ui-assets"], "facelivenessdetector-assets");
  if (!existsSync(assetsSource)) throw new Error("facelivenessdetector-assets not found in the assets package");
  cpSync(assetsSource, assetsOut, { recursive: true });

  console.log(`Face liveness SDK ${packages[0].version} installed under apps/portal/public (gitignored).`);
} finally {
  rmSync(work, { recursive: true, force: true });
}
