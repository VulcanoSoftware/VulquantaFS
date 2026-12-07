import { ContentCopy, Download } from "@mui/icons-material";
import {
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

// A docker/podman memory size: bytes, or a number followed by b, k, m
// or g, optionally fractional (0.5g).
const MEMORY_LIMIT_PATTERN = /^\d+(?:\.\d+)?[bkmg]?$/i;

type PathStyle = "unix" | "windows";
type Variant = "run" | "compose";
type Registry = "dockerhub" | "ghcr";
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
  // True when a config proxy points at a loopback address or is marked as
  // running on the host: the container then needs host.docker.internal
  // mapped to the host to reach it.
  needsHostGateway?: boolean;
}

const defaultHostPath = (style: PathStyle, dirName: string): string =>
  style === "windows"
    ? `C:\\Users\\user\\${dirName}`
    : `/home/user/${dirName}`;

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
  needsHostGateway = false,
}: DockerRunPanelProps) {
  const [variant, setVariant] = useState<Variant>("run");
  const [registry, setRegistry] = useState<Registry>("dockerhub");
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
  // Off leaves the container with the engine's default (all of the
  // host's memory); on caps it through the cgroup memory limit.
  const [limitMemory, setLimitMemory] = useState(false);
  const [memoryLimit, setMemoryLimit] = useState("4g");
  const [copied, setCopied] = useState(false);

  const engineName = engine === "podman" ? "Podman" : "Docker";

  // Pick the path style of the visitor's machine once, on the client.
  useEffect(() => {
    if (window.navigator.userAgent.includes("Windows")) {
      setPathStyle("windows");
      setHostPath(defaultHostPath("windows", hostDirName));
    }
  }, [hostDirName]);

  const changeStyle = (style: PathStyle | null) => {
    if (!style) return;
    setPathStyle(style);
    setHostPath(defaultHostPath(style, hostDirName));
  };

  const uniquePorts = Array.from(new Set(ports.filter((p) => p > 0)));
  const selectedImage = registry === "ghcr" ? ghcrImage : image;
  const trimmedMemoryLimit = memoryLimit.trim();
  const memoryLimitValid = MEMORY_LIMIT_PATTERN.test(trimmedMemoryLimit);
  const applyMemoryLimit = limitMemory && memoryLimitValid;

  const runCommand = [
    `${engine} run`,
    detached ? "-d --restart unless-stopped" : "-it",
    "--pull=always",
    `--name ${containerName}`,
    ...(asRoot ? ["--user root"] : []),
    ...(applyMemoryLimit ? [`--memory ${trimmedMemoryLimit}`] : []),
    ...(needsHostGateway
      ? ["--add-host=host.docker.internal:host-gateway"]
      : []),
    ...uniquePorts.map((p) => `-p ${p}:${p}`),
    ...envVars.map((name) => `-e ${name}`),
    `-v "${hostPath}:${dataDir}"`,
    `${selectedImage}:latest`,
    ...(logToFile && !detached ? ["2>&1 | tee vulquantafslog.txt"] : []),
  ].join(" ");

  // Compose reads the passphrase from a .env file next to it, so the
  // value never sits in the compose file itself.
  const composeFile = [
    "services:",
    `  ${containerName}:`,
    `    image: ${selectedImage}:latest`,
    `    container_name: ${containerName}`,
    ...(asRoot ? ["    user: root"] : []),
    ...(applyMemoryLimit ? [`    mem_limit: ${trimmedMemoryLimit}`] : []),
    "    pull_policy: always",
    "    restart: unless-stopped",
    ...(uniquePorts.length > 0
      ? ["    ports:", ...uniquePorts.map((p) => `      - "${p}:${p}"`)]
      : []),
    ...(envVars.length > 0
      ? [
          "    environment:",
          ...envVars.map((name) => `      ${name}: \${${name}}`),
        ]
      : []),
    ...(needsHostGateway
      ? [
          "    extra_hosts:",
          '      - "host.docker.internal:host-gateway"',
        ]
      : []),
    "    volumes:",
    `      - "${hostPath}:${dataDir}"`,
    "",
  ].join("\n");

  const composeUpCommand =
    engine === "podman" ? "podman-compose up -d" : "docker compose up -d";

  const text = variant === "run" ? runCommand : composeFile;

  const copy = () => {
    navigator.clipboard.writeText(text).then(() => {
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    });
  };

  return (
    <Box>
      <Typography variant="h6" gutterBottom>
        Docker / Podman
      </Typography>
      <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
        Put the downloaded config.yaml into the directory below; the
        sessions, the salt and the cache are written next to it.
      </Typography>
      {needsHostGateway && (
        <Typography variant="body2" color="warning.main" sx={{ mb: 2 }}>
          A proxy in the config runs on the host, which the container
          cannot reach through a loopback address (127.0.0.1 or localhost
          is the container itself). The commands below map
          <code>host.docker.internal</code>{" "}
          to the host — fill in{" "}
          <code>host.docker.internal:port</code>{" "}
          for such proxies in the Network section (or a bridge address like
          172.17.0.1) instead of a loopback address or an unresolvable
          hostname.
        </Typography>
      )}
      <Box sx={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: 2, mb: 2 }}>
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
      <Box sx={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: 2, mb: 2 }}>
        <Typography variant="body2" color="text.secondary">
          Engine:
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
      <Box sx={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: 2, mb: 2 }}>
        <Typography variant="body2" color="text.secondary">
          Registry:
        </Typography>
        <ToggleButtonGroup
          value={registry}
          exclusive
          onChange={(_, value: Registry | null) => value && setRegistry(value)}
          size="small"
        >
          <ToggleButton value="dockerhub">Docker Hub</ToggleButton>
          <ToggleButton value="ghcr">GHCR</ToggleButton>
        </ToggleButtonGroup>
      </Box>
      <Box sx={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: 2, mb: 2 }}>
        <Typography variant="body2" color="text.secondary">
          Path Style:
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
      <ConfigTextField
        label="Directory of config.yaml"
        value={hostPath}
        onChange={(e) => setHostPath(e.target.value)}
        width="100%"
        sx={{ mb: 1 }}
      />
      {variant === "run" && (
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
      )}
      <FormControlLabel
        label="Run the container as root"
        control={
          <Checkbox
            checked={asRoot}
            onChange={(e) => setAsRoot(e.target.checked)}
            size="small"
          />
        }
        sx={{ mb: asRoot ? 0 : 1 }}
      />
      {asRoot && (
        <Typography variant="body2" color="text.secondary" sx={{ mb: 1 }}>
          The image runs as the unprivileged user &quot;vulquantafs&quot; by default; root
          is only needed when it cannot read or write the directory mounted
          below (a warning about permissions in the container logs).
        </Typography>
      )}
      <FormControlLabel
        label="Limit the container's memory"
        control={
          <Checkbox
            checked={limitMemory}
            onChange={(e) => setLimitMemory(e.target.checked)}
            size="small"
          />
        }
        sx={{ mb: limitMemory ? 0 : 1 }}
      />
      {limitMemory && (
        <>
          <ConfigTextField
            label="Maximum memory"
            value={memoryLimit}
            onChange={(e) => setMemoryLimit(e.target.value)}
            error={!memoryLimitValid}
            helperText={
              memoryLimitValid
                ? "Bytes, or a number followed by b, k, m or g (e.g. 512m, 4g). The startup report shows it as the cgroup memory limit."
                : "A number, optionally followed by b, k, m or g (e.g. 512m, 4g)."
            }
            sx={{ mb: 1 }}
          />
          {!memoryLimitValid && (
            <Typography variant="body2" color="error" sx={{ mb: 1 }}>
              The limit is left out of the commands until it is a valid
              memory size.
            </Typography>
          )}
        </>
      )}
      {variant === "run" && !detached && (
        <>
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
          {logToFile && (
            <Typography variant="body2" color="text.secondary" sx={{ mb: 1 }}>
              Pipes the container output through <code>tee</code> into
              <code> vulquantafslog.txt</code> in the directory the command runs
              from; the log still shows in the terminal.
            </Typography>
          )}
        </>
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
              onClick={() => saveTextFile("docker-compose.yml", composeFile)}
              sx={{ color: "grey.400" }}
            >
              Download docker-compose.yml
            </Button>
          )}
        </Box>
      </Box>
      {variant === "compose" && (
        <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
          Start it with <code>{composeUpCommand}</code> from the directory
          that holds the file.
        </Typography>
      )}
      {envVars.length > 0 && (
        <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
          {variant === "run" ? (
            <>
              Export{" "}
              {envVars.map((name, i) => (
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
              {envVars.map((name, i) => (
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
