import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { Validator } from "jsonschema";

const schemaPath = process.argv[2];
if (!schemaPath) throw new Error("Pass the downloaded official Teams1.22 schema file.");
const schema = JSON.parse(readFileSync(resolve(schemaPath), "utf8").replace(/^\uFEFF/, ""));
const example = "00000000-0000-0000-0000-000000000000";
const manifest = JSON.parse(
  readFileSync(resolve("apps", "examiner", "teams", "manifest.json"), "utf8")
    .replaceAll("{{EXAMINER_FQDN}}", "examiner.example.com")
    .replaceAll("{{TEAMS_APP_ID}}", example)
    .replaceAll("{{API_APP_ID}}", example),
);
const result = new Validator().validate(manifest, schema);
if (!result.valid) {
  throw new Error(result.errors.map((error) => error.stack).join("\n"));
}
if (manifest.manifestVersion !== "1.22") throw new Error("Unexpected Teams schema version.");
console.log("Official Teams1.22 manifest schema: passed");
