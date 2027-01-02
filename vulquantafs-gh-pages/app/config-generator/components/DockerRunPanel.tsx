import { ContentCopy, Download } from "@mui/icons-material";
import {
  Alert,
  AlertTitle,
  Box,
  Button,
  Checkbox,
  FormControlLabel,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
} from "@mui/material";
import { useEffect, useState } from "react";
import { ConfigTextField } from "./ConfigTextField";
import { Explained } from "./Explained";
import { closedPorts, composeFile, KeptCompose, passesVariable } from "../compose-file";
import { importCompose, ImportedCompose } from "../compose-import";
import {
  ENGINE_LOG_FILES,
  ENGINE_LOG_MB,
  LOG_DEFAULTS,
  LogSettings,
  logSettingsError,
} from "../log-container";
import { LoadFileButton } from "./LoadFileButton";
import { LogFilesField } from "./LogFilesField";
import { copyText } from "../../lib/copy-text";
import { DOCKERHUB_HAS_TAG, IMAGE_TAG, IS_PREVIEW_IMAGE } from "../../lib/coordinates";

type PathStyle = "unix" | "windows";
type Variant = "run" | "compose";
// "file" is the image of an imported compose file.
type Registry = "dockerhub" | "ghcr" | "file";
type Engine = "docker" | "podman";

interface DockerRunPanelProps {
  // Docker Hub image without a tag, e.g. "vulcanosoftware/vulquantafs".
  image: string;
  // GHCR image without a tag, e.g. "ghcr.io/vulcanosoftware/vulquantafs/vulquantafs".
  ghcrImage: string;
  // Container name and the directory the image reads its config from.
  containerName: string;
  dataDir: string;
  // Directory name suggested on the host, e.g. ".vulquantafs".
  hostDirName: string;
  // Ports to publish, container port = host port.
  ports: number[];
  // Environment variables passed through from the shell (-e NAME).
  envVars: string[];
  // A proxy runs on the Docker host: map host.docker.internal to it (Docker
  // Desktop has the name already; on Linux it needs host-gateway).
  hostGateway?: boolean;
  // The config uses a Telegram user account, so the first start asks for a
  // phone number and a code, which needs a terminal.
  needsLogin?: boolean;
}

// Memory limit the generated command starts with. A bulk upload of 20,000
// files plus a few 1-10 GB streams peaked at 2.8 GiB; without a limit the
// kernel kills the whole host's biggest process instead of just this one.
const DEFAULT_MEMORY_LIMIT = "3g";
const MEMORY_LIMIT_PATTERN = /^[1-9][0-9]*(\.[0-9]+)?[bkmg]$/i;

const LOG_FILE = "vulquantafslog.txt";

const defaultHostPath = (style: PathStyle, dirName: string): string =>
  style === "windows"
    ? `C:\\Users\\user\\${dirName}`
    : `/home/user/${dirName}`;

const defaultLogDir = (style: PathStyle): string =>
  style === "windows" ? "D:\\vulquantafs-logs" : "/mnt/usb/vulquantafs-logs";

const saveTextFile = (name: string, text: string) => {
  const url = URL.createObjectURL(new Blob([text], { type: "text/yaml" }));
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  URL.revokeObjectURL(url);
};

// The docker or podman run command, or the docker-compose.yml, for the
// config the form describes: one published port each, the data directory
// mounted where the image expects it and the passphrase variable passed
// through when encryption reads one.
export function DockerRunPanel({
  image,
  ghcrImage,
  containerName,
  dataDir,
  hostDirName,
  ports,
  envVars,
  hostGateway = false,
  needsLogin = false,
}: DockerRunPanelProps) {
  const [variant, setVariant] = useState<Variant>("run");
  const [registry, setRegistry] = useState<Registry>(
    DOCKERHUB_HAS_TAG ? "dockerhub" : "ghcr"
  );
  const [engine, setEngine] = useState<Engine>("docker");
  const [pathStyle, setPathStyle] = useState<PathStyle>("unix");
  const [hostPath, setHostPath] = useState(defaultHostPath("unix", hostDirName));
  const [detached, setDetached] = useState(false);
  // The image runs as the unprivileged "vulquantafs" user; root is an opt-in
  // override for host directories it cannot read or write.
  const [asRoot, setAsRoot] = useState(false);
  // Attached runs only: a detached container's output goes to the engine's
  // logs, so there is nothing to tee.
  const [logToFile, setLogToFile] = useState(false);
  const [logFiles, setLogFiles] = useState(false);
  const [log, setLog] = useState<LogSettings>({
    dir: defaultLogDir("unix"),
    ...LOG_DEFAULTS,
  });
  // Off by default: logs the memory use every minute and, when it grows
  // large, what holds it. Only useful while chasing a memory problem.
  const [memoryMonitor, setMemoryMonitor] = useState(false);
  const [memoryTracing, setMemoryTracing] = useState(false);
  const [memoryLimit, setMemoryLimit] = useState(DEFAULT_MEMORY_LIMIT);
  const [copied, setCopied] = useState(false);

  const [imported, setImported] = useState<ImportedCompose | null>(null);
  const [importError, setImportError] = useState<string | null>(null);
  const [openPorts, setOpenPorts] = useState(false);
  const kept: KeptCompose | null = imported?.kept ?? null;

  const engineName = engine === "podman" ? "Podman" : "Docker";

  // Pick the path style of the visitor's machine once, on the client.
  useEffect(() => {
    if (window.navigator.userAgent.includes("Windows")) {
      setPathStyle("windows");
      setHostPath(defaultHostPath("windows", hostDirName));
      setLog((current) => ({ ...current, dir: defaultLogDir("windows") }));
    }
  }, [hostDirName]);

  const changeStyle = (style: PathStyle | null) => {
    if (!style) return;
    setPathStyle(style);
    setHostPath(defaultHostPath(style, hostDirName));
    setLog((current) => ({ ...current, dir: defaultLogDir(style) }));
  };

  const loadCompose = (text: string, name: string) => {
    let read: ImportedCompose;
    try {
      read = importCompose(text, name, dataDir);
    } catch (err) {
      setImportError(err instanceof Error ? err.message : String(err));
      return;
    }
    const style: PathStyle =
      read.hostPath === null
        ? pathStyle
        : /^[A-Za-z]:[\\/]/.test(read.hostPath)
          ? "windows"
          : "unix";
    setImportError(null);
    setImported(read);
    setOpenPorts(false);
    setVariant("compose");
    setEngine(read.engine);
    setRegistry(
      read.registry === "dockerhub" && !DOCKERHUB_HAS_TAG ? "ghcr" : read.registry
    );
    setPathStyle(style);
    setHostPath(read.hostPath ?? defaultHostPath(style, hostDirName));
    setAsRoot(read.asRoot);
    setMemoryLimit(read.memoryLimit);
    setMemoryMonitor(read.memoryMonitor);
    setMemoryTracing(read.memoryTracing);
    setLogFiles(read.log !== null);
    setLog(read.log ?? { dir: defaultLogDir(style), ...LOG_DEFAULTS });
  };

  // The settings stay; only what the form has no field for goes.
  const forgetImport = () => {
    // Without the file, a variable in the path would be taken literally.
    if (kept?.hostPathHasVariables) setHostPath(defaultHostPath(pathStyle, hostDirName));
    setImported(null);
    if (registry === "file") setRegistry(DOCKERHUB_HAS_TAG ? "dockerhub" : "ghcr");
  };

  const uniquePorts = Array.from(new Set(ports.filter((p) => p > 0)));
  const ownImage = registry === "file" ? kept?.source?.image : null;
  const selectedImage =
    ownImage ??
    `${registry === "dockerhub" && DOCKERHUB_HAS_TAG ? image : ghcrImage}:${IMAGE_TAG}`;
  // Empty or malformed means no limit, so a half-typed value never reaches
  // the command.
  const memory = MEMORY_LIMIT_PATTERN.test(memoryLimit.trim())
    ? memoryLimit.trim().toLowerCase()
    : null;

  // Compose only: a second container writes the log files.
  const composeLogs = variant === "compose" && engine === "docker" && logFiles;
  const logError = !composeLogs
    ? null
    : kept && `${kept.service}-logs` in kept.services
      ? `Your file already has another container called ${kept.service}-logs`
      : logSettingsError(log);

  // An imported file decides itself which ports are open.
  const portsLeftClosed = kept ? closedPorts(kept, uniquePorts) : [];
  const unknownVars =
    variant === "compose" && kept
      ? envVars.filter((name) => passesVariable(kept, name) === "unknown")
      : [];
  // Variables the .env file has to have.
  const envFileVars =
    variant === "compose" && kept
      ? envVars.filter((name) => passesVariable(kept, name) === "no")
      : envVars;
  const serviceName = kept?.service ?? containerName;
  // A browser calls a second download "docker-compose (1).yml".
  const composeName = (kept?.fileName ?? "docker-compose.yml").replace(
    /^((?:docker-)?compose) ?\(\d+\)(?=\.ya?ml$)/i,
    "$1"
  );

  const runCommand = [
    `${engine} run`,
    detached ? "-d --restart unless-stopped" : "-it",
    "--pull=always",
    `--name ${kept?.container ?? containerName}`,
    // Without a limit the engine keeps all output there ever was.
    engine === "podman"
      ? `--log-driver=k8s-file --log-opt max-size=${ENGINE_LOG_MB}m`
      : `--log-driver=json-file --log-opt max-size=${ENGINE_LOG_MB}m --log-opt max-file=${ENGINE_LOG_FILES}`,
    ...(asRoot ? ["--user root"] : []),
    ...(memory ? [`--memory=${memory} --memory-swap=${memory}`] : []),
    "-e MALLOC_ARENA_MAX=2",
    ...(memoryMonitor ? ["-e VULQUANTAFS_MEMORY_MONITOR=1"] : []),
    ...(memoryMonitor && memoryTracing ? ["-e VULQUANTAFS_TRACEMALLOC=1"] : []),
    ...uniquePorts.map((p) => `-p ${p}:${p}`),
    ...(hostGateway ? ["--add-host=host.docker.internal:host-gateway"] : []),
    ...envVars.map((name) => `-e ${name}`),
    `-v "${hostPath}:${dataDir}"`,
    selectedImage,
    ...(logToFile && !detached ? [`2>&1 | tee ${LOG_FILE}`] : []),
  ].join(" ");

  // Compose reads the passphrase from a .env file next to it, so the
  // value never sits in the compose file itself.
  const composeYaml = composeFile({
    engine,
    containerName,
    dataDir,
    hostPath,
    image: registry === "file" && kept?.source ? null : selectedImage,
    asRoot,
    memory,
    ports: !kept ? uniquePorts : openPorts ? portsLeftClosed : [],
    hostGateway,
    memoryMonitor,
    memoryTracing,
    envVars,
    log: composeLogs && !logError ? log : null,
    kept,
  });

  const quotedName = /^[\w.-]+$/.test(composeName)
    ? composeName
    : pathStyle === "windows"
      ? `"${composeName}"`
      : `'${composeName.replace(/'/g, "'\\''")}'`;
  const composeCommand = [
    engine === "podman" ? "podman-compose" : "docker compose",
    // Other names are not found without it.
    ...(/^(?:docker-)?compose\.ya?ml$/.test(composeName) ? [] : [`-f ${quotedName}`]),
  ].join(" ");
  const composeUpCommand = `${composeCommand} up -d`;

  const loginCommand = `${composeCommand} run --rm ${serviceName}`;

  const text = variant === "run" ? runCommand : composeYaml;

  const copy = () => {
    copyText(text).then(() => {
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    });
  };

  return (
    <Box>
      <Typography variant="h6" gutterBottom>
        Start the Server
      </Typography>
      <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
        The server runs in Docker, a free program you install first (
        <a href="https://docs.docker.com/get-started/get-docker/" target="_blank" rel="noopener noreferrer">
          <u>get Docker</u>
        </a>
        ). Answer the questions below; the command changes along with them.
      </Typography>
      {IS_PREVIEW_IMAGE && (
        <Alert severity="warning" sx={{ mb: 2 }}>
          These commands run the image <code>{IMAGE_TAG}</code>, built from unreviewed pull
          request code. It gets full access to the mounted directory and to any passphrase you
          pass in. Point it at a copy or a test directory, not your production data. The image is
          built separately from this page; if the pull fails, wait a few minutes (see the pull
          request comment for its status).
          {!DOCKERHUB_HAS_TAG && " Preview images of this repository are only on GHCR."}
        </Alert>
      )}
      <Explained id="composeImport">
        <LoadFileButton
          label="Load Existing docker-compose.yml"
          onLoad={loadCompose}
          onError={setImportError}
        />
      </Explained>
      {importError && (
        <Alert severity="error" onClose={() => setImportError(null)} sx={{ mb: 2 }}>
          The file could not be read as a compose file: {importError}.
          {imported && " The one you loaded before is still in use."}
        </Alert>
      )}
      {imported && (
        <Alert
          severity="success"
          action={
            <Button color="inherit" size="small" onClick={forgetImport}>
              Forget
            </Button>
          }
          sx={{ mb: 2 }}
        >
          <AlertTitle>{composeName} was loaded</AlertTitle>
          {imported.notes.length > 0 && (
            <Box component="ul" sx={{ m: 0, mb: 1, pl: 2.5, overflowWrap: "anywhere" }}>
              {imported.notes.map((note) => (
                <li key={note}>{note}</li>
              ))}
            </Box>
          )}
          {imported.unchanged.length > 0 && (
            <>
              Kept as it was:
              <Box component="ul" sx={{ m: 0, pl: 2.5, overflowWrap: "anywhere" }}>
                {imported.unchanged.map((line) => (
                  <li key={line}>{line}</li>
                ))}
              </Box>
            </>
          )}
          {variant === "run" && (
            <Box sx={{ mt: 1 }}>
              These are only in the compose file, not in the command of{" "}
              <b>{engine} run</b>.
            </Box>
          )}
        </Alert>
      )}
      {variant === "compose" && portsLeftClosed.length > 0 && (
        <Explained id="composePorts">
          <FormControlLabel
            label={`Also open port ${portsLeftClosed.join(" and ")}, which your file does not open`}
            control={
              <Checkbox
                checked={openPorts}
                onChange={(e) => setOpenPorts(e.target.checked)}
                size="small"
              />
            }
          />
        </Explained>
      )}
      <Explained id="dockerVariant">
        <Box sx={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: 2 }}>
          <ToggleButtonGroup
            value={variant}
            exclusive
            onChange={(_, value: Variant | null) => value && setVariant(value)}
            size="small"
          >
            <ToggleButton value="run">{engine} run</ToggleButton>
            <ToggleButton value="compose">{engine} compose</ToggleButton>
          </ToggleButtonGroup>
        </Box>
      </Explained>
      <Explained id="dockerEngine">
        <Box sx={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: 2 }}>
          <Typography variant="body2" color="text.secondary">
            Program:
          </Typography>
          <ToggleButtonGroup
            value={engine}
            exclusive
            onChange={(_, value: Engine | null) => value && setEngine(value)}
            size="small"
          >
            <ToggleButton value="docker">Docker</ToggleButton>
            <ToggleButton value="podman">Podman</ToggleButton>
          </ToggleButtonGroup>
        </Box>
      </Explained>
      <Explained id="dockerRegistry">
        <Box sx={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: 2 }}>
          <Typography variant="body2" color="text.secondary">
            Download from:
          </Typography>
          <ToggleButtonGroup
            value={registry}
            exclusive
            onChange={(_, value: Registry | null) => value && setRegistry(value)}
            size="small"
          >
            <ToggleButton value="dockerhub" disabled={!DOCKERHUB_HAS_TAG}>
              Docker Hub
            </ToggleButton>
            <ToggleButton value="ghcr">GHCR</ToggleButton>
            {kept?.source && <ToggleButton value="file">Your file</ToggleButton>}
          </ToggleButtonGroup>
        </Box>
      </Explained>
      <Explained id="dockerPathStyle">
        <Box sx={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: 2 }}>
          <Typography variant="body2" color="text.secondary">
            Computer:
          </Typography>
          <ToggleButtonGroup
            value={pathStyle}
            exclusive
            onChange={(_, style) => changeStyle(style)}
            size="small"
          >
            <ToggleButton value="unix">Unix</ToggleButton>
            <ToggleButton value="windows">Windows</ToggleButton>
          </ToggleButtonGroup>
        </Box>
      </Explained>
      <Explained id="dockerDir">
        <ConfigTextField
          label="Directory of config.yaml"
          value={hostPath}
          onChange={(e) => setHostPath(e.target.value)}
          width="100%"
          sx={{ mb: 1 }}
        />
      </Explained>
      {variant === "run" && (
        <Explained id="dockerDetached">
          <FormControlLabel
            label={`Run in the background and restart with ${engineName}`}
            control={
              <Checkbox
                checked={detached}
                onChange={(e) => setDetached(e.target.checked)}
                size="small"
              />
            }
            sx={{ mb: 1 }}
          />
        </Explained>
      )}
      <Explained id="dockerRoot">
        <FormControlLabel
          label="Run the container as root"
          control={
            <Checkbox
              checked={asRoot}
              onChange={(e) => setAsRoot(e.target.checked)}
              size="small"
            />
          }
          sx={{ mb: 0 }}
        />
      </Explained>
      <Explained id="dockerMemory">
        <ConfigTextField
          label="Memory limit (empty for none)"
          value={memoryLimit}
          onChange={(e) => setMemoryLimit(e.target.value)}
          width="100%"
          sx={{ mb: 1 }}
        />
      </Explained>
      <Explained id="memoryMonitor">
        <FormControlLabel
          control={
            <Checkbox
              checked={memoryMonitor}
              onChange={(e) => {
                setMemoryMonitor(e.target.checked);
                if (!e.target.checked) setMemoryTracing(false);
              }}
            />
          }
          label="Log memory use (one line per minute, plus a breakdown when it grows large)"
        />
      </Explained>
      {memoryMonitor && (
        <Explained id="memoryTracing">
          <FormControlLabel
            control={
              <Checkbox
                checked={memoryTracing}
                onChange={(e) => setMemoryTracing(e.target.checked)}
              />
            }
            label="Also record where memory is allocated (slower, for diagnosing a leak)"
          />
        </Explained>
      )}
      {variant === "run" && !detached && (
        <>
          <Explained id="logToFile">
            <FormControlLabel
              label="Log to txt file"
              control={
                <Checkbox
                  checked={logToFile}
                  onChange={(e) => setLogToFile(e.target.checked)}
                  size="small"
                />
              }
              sx={{ mb: 1 }}
            />
          </Explained>
        </>
      )}
      {variant === "compose" && engine === "docker" && (
        <LogFilesField
          enabled={logFiles}
          onEnabledChange={setLogFiles}
          log={log}
          onChange={(change) => setLog((current) => ({ ...current, ...change }))}
          error={logError}
        />
      )}
      {variant === "compose" && engine === "podman" && (
        <Typography variant="body2" color="text.secondary" sx={{ mb: 1 }}>
          Writing the log to files of your own is available for Docker only.
        </Typography>
      )}
      <Box
        sx={{
          bgcolor: "rgba(10, 16, 30, 0.8)",
          color: "grey.100",
          p: 2,
          borderRadius: 2,
          border: "1px solid rgba(var(--dcfs-accent-rgb), 0.25)",
        }}
      >
        <Typography
          variant="body2"
          component="code"
          sx={{
            display: "block",
            whiteSpace: variant === "run" ? "normal" : "pre",
            wordBreak: "break-all",
            fontFamily: "monospace",
            fontSize: "0.75rem",
            overflowX: "auto",
          }}
        >
          {text}
        </Typography>
        <Box sx={{ display: "flex", gap: 1, mt: 1 }}>
          <Button
            size="small"
            startIcon={<ContentCopy />}
            onClick={copy}
            sx={{ color: "grey.400" }}
          >
            {copied ? "Copied" : variant === "run" ? "Copy Command" : "Copy"}
          </Button>
          {variant === "compose" && (
            <Button
              size="small"
              startIcon={<Download />}
              onClick={() => saveTextFile(composeName, composeYaml)}
              sx={{ color: "grey.400" }}
            >
              Download {composeName}
            </Button>
          )}
        </Box>
      </Box>
      {variant === "run" && (
        <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
          Put config.yaml in the folder above, open a terminal, paste this
          command and press Enter.
        </Typography>
      )}
      {variant === "compose" && (
        <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
          {kept
            ? `Make a copy of your old ${composeName} and replace it with this one.`
            : `Put config.yaml in the folder above and save this as ${composeName}.`}{" "}
          Open a terminal in the folder of {composeName} and start the server
          with{" "}
          <code>{composeUpCommand}</code>.
        </Typography>
      )}
      {needsLogin && (
        <Alert severity="info" sx={{ mt: 1 }}>
          <b>The first time only:</b> this config also uses your own Telegram
          account, so the server asks for your phone number and the code
          Telegram sends you.{" "}
          {variant === "run" ? (
            <>
              Leave &quot;Run in the background&quot; off for that first start,
              so you can type them.
            </>
          ) : (
            <>
              You cannot type them with <code>{composeUpCommand}</code>. So first
              start it once with <code>{loginCommand}</code>, log in, and press
              Ctrl+C. After that, <code>{composeUpCommand}</code> is always
              enough.
            </>
          )}{" "}
          To avoid this, leave every setting for your own Telegram account
          off.
        </Alert>
      )}
      {unknownVars.length > 0 && (
        <Alert severity="warning" sx={{ mt: 1 }}>
          The server does not start without <b>{unknownVars.join(" and ")}</b>. Your
          compose file has an <code>env_file</code>, which this page cannot see.
          Check that it has the line <code>{unknownVars[0]}=...</code>, and add it
          if not.
        </Alert>
      )}
      {envFileVars.length > 0 && (
        <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
          {variant === "run" ? (
            <>
              Export{" "}
              {envFileVars.map((name, i) => (
                <span key={name}>
                  {i > 0 ? " and " : ""}
                  <code>{name}</code>
                </span>
              ))}{" "}
              in the shell first; {engineName} passes the value through
              without it appearing in the command.
            </>
          ) : (
            <>
              Put{" "}
              {envFileVars.map((name, i) => (
                <span key={name}>
                  {i > 0 ? " and " : ""}
                  <code>{name}=...</code>
                </span>
              ))}{" "}
              into a <code>.env</code> file next to the compose file and keep
              that file out of version control.
            </>
          )}
        </Typography>
      )}
    </Box>
  );
}
