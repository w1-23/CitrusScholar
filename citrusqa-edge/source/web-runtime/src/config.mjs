import fs from "node:fs";
import path from "node:path";

function readEnvFile(file) {
  const values = {};
  try {
    const text = fs.readFileSync(file, "utf8");
    for (const raw of text.split("\n")) {
      const line = raw.trim();
      if (!line || line.startsWith("#") || !line.includes("=")) continue;
      const index = line.indexOf("=");
      let value = line.slice(index + 1).trim();
      if (value.length >= 2 && (value[0] === '"' || value[0] === "'") && value[0] === value[value.length - 1]) {
        value = value.slice(1, -1);
      }
      values[line.slice(0, index).trim()] = value;
    }
  } catch {
    /* missing env file is a valid empty configuration */
  }
  return values;
}

const projectRoot = path.resolve(import.meta.dirname, "..", "..");
const envFile = process.env.CITRUSWEB_RUNTIME_ENV || path.join(projectRoot, ".runtime", "runtime.env");
const fileEnv = readEnvFile(envFile);

function env(name, fallback = "") {
  const value = process.env[name] ?? fileEnv[name] ?? fallback;
  return String(value).trim();
}

export const config = {
  projectRoot,
  runtimeDir: env("CITRUSWEB_RUNTIME", path.join(projectRoot, ".runtime")),
  apiBase: env("CITRUSWEB_API_BASE", "http://127.0.0.1:8100").replace(/\/$/, ""),
  internalToken: env("CITRUSWEB_INTERNAL_TOKEN"),
  port: Number(env("CITRUSWEB_RUNTIME_PORT", "8200")),
  host: env("CITRUSWEB_RUNTIME_HOST", "127.0.0.1"),
  model: env("CITRUSWEB_MODEL", "deepseek-v4.1-flash"),
  upstreamBase: env("CITRUSWEB_MODEL_BASE", "https://opencode.ai/inference/go/openai/v1").replace(/\/+$/, ""),
  maxSessions: Number(env("CITRUSWEB_MAX_SESSIONS", "32")),
  idleMinutes: Number(env("CITRUSWEB_SESSION_IDLE_MINUTES", "15")),
  askTimeoutMs: Number(env("CITRUSWEB_ASK_TIMEOUT_MS", "0")),
};

export const paths = {
  agentDir: path.join(config.runtimeDir, "pi"),
  sessions: path.join(config.runtimeDir, "sessions"),
  logs: path.join(config.runtimeDir, "logs"),
};

for (const dir of [paths.agentDir, paths.sessions, paths.logs]) {
  fs.mkdirSync(dir, { recursive: true });
}
process.env.PI_CODING_AGENT_DIR = paths.agentDir;
