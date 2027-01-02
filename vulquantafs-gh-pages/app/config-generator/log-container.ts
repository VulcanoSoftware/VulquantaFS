// The container next to the server that keeps its log: Vector reads the
// output of the server's container and writes it to files in a directory of
// the user's choice. Vector itself knows no limits, so it also runs ``tidy.sh``
// below, which splits, compresses and removes those files.

export type LogSplit = "never" | "hour" | "day" | "month";

export interface LogSettings {
  // Directory on the host.
  dir: string;
  // Write nothing while ``dir`` is not on a disk of its own (unplugged).
  separateDisk: boolean;
  split: LogSplit;
  splitMb: number;
  // gzip level; 0 leaves the files as they are.
  gzipLevel: number;
  // 0 keeps everything there is room for.
  keepDays: number;
  maxTotalMb: number;
}

export const LOG_DEFAULTS: Omit<LogSettings, "dir"> = {
  separateDisk: true,
  split: "day",
  splitMb: 50,
  gzipLevel: 6,
  keepDays: 0,
  maxTotalMb: 10240,
};

export const LOG_MAX_SPLIT_MB = 1024;
// Less would leave too little room for an ordinary burst of output.
export const LOG_MIN_SPLIT_MB = 5;
// What ``sweep`` below keeps free, and some to keep.
export const LOG_MIN_PARTS = 8;

const VECTOR_IMAGE = "timberio/vector:0.64.0-alpine";

// What the engine keeps itself of the output of one container.
export const ENGINE_LOG_MB = 10;
export const ENGINE_LOG_FILES = 3;

// Why these settings cannot be used; null when they can.
export const logSettingsError = (log: LogSettings): string | null => {
  const whole = (value: number, min: number, max: number) =>
    Number.isInteger(value) && value >= min && value <= max;
  if (log.dir.trim() === "") return "Fill in a directory for the log files";
  if (!/^(\/|[A-Za-z]:[\\/])/.test(log.dir.trim()))
    return "The directory for the log files must be a full path";
  // It separates the parts of a volume in a compose file.
  if (log.dir.trim().replace(/^[A-Za-z]:/, "").includes(":"))
    return "The directory for the log files cannot have a colon in its name";
  if (/\p{Cc}/u.test(log.dir.trim()))
    return "The directory for the log files cannot have a tab or a line break in its name";
  if (!whole(log.splitMb, LOG_MIN_SPLIT_MB, LOG_MAX_SPLIT_MB))
    return `The size of one log file must be a whole number of MB from ${LOG_MIN_SPLIT_MB} to ${LOG_MAX_SPLIT_MB}`;
  if (!whole(log.keepDays, 0, 36500))
    return "The number of days must be a whole number, 0 for no time limit";
  if (!whole(log.maxTotalMb, LOG_MIN_PARTS * log.splitMb, 1e9))
    return `All log files together need at least ${LOG_MIN_PARTS * log.splitMb} MB: ${LOG_MIN_PARTS} times the size of one file`;
  return null;
};

// For both scripts below. Our own files only, whatever else is in the directory.
const COMMON = String.raw`
cd "$LOG_DIR" || exit 1
say() { echo "logs: $*" > "$LOG_MESSAGES"; }
now=$(date -u +%s)
last= current=
[ ! -f "$LOG_STATE" ] || read -r last current < "$LOG_STATE"
ours() {
  name=$LOG_NAME-[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]_[0-9][0-9]-[0-9][0-9]-[0-9][0-9].log
  find . -maxdepth 1 -type f '(' -name "$name" -o -name "$name.gz" -o -name "$name.gz.part" ')' ! -name "$current" -exec stat -c '%n %s %Y' {} +
}
`.trim();

// Run by Vector every 5 seconds, which ends it when it takes longer than that.
// Prints the file to write to, as JSON.
const TIDY = String.raw`
# The disk is gone or read-only: start over, which waits for it to return.
if ! (probe=$(mktemp .write-test.XXXXXX) && rm "$probe") 2> /dev/null; then
  say "cannot write to the log directory any more"
  kill -TERM 1
  exit 1
fi

# A new file for every period, and when the current one is large enough.
period=$(date -u "+$LOG_PERIOD")
changed=
size=$(stat -c %s "$current" 2> /dev/null || echo 0)
if [ "$period" != "$last" ] || [ "$size" -ge $((LOG_SPLIT_MB * 1048576)) ]; then
  current=$LOG_NAME-$(date -u +%Y-%m-%d_%H-%M-%S).log
  echo "$period $current" > "$LOG_STATE"
  changed=1
fi
echo "{\"current\": \"$current\"}"

# What is over the limit, oldest first, and what is too old. Kept free: three
# times the size of a file for the current one, which can grow by two more
# before this runs again, and as much for the compressed copy of such a file,
# which is there together with the file itself for a while.
sweep() {
  room=$((LOG_MAX_TOTAL_MB - 3 * LOG_SPLIT_MB))
  [ "$LOG_GZIP_LEVEL" -eq 0 ] || room=$((room - 3 * LOG_SPLIT_MB))
  ours | sort -r | awk -v room="$room" -v days="$LOG_KEEP_DAYS" -v now="$now" '
    { used += $2 }
    used > room * 1048576 || (days > 0 && now - $3 > days * 86400) { print $1 }
  ' | while read -r file; do rm -f "$file"; done
}
[ -z "$changed" ] && [ $((now % 60)) -ge 5 ] || sweep
`.trim();

// Compresses one finished file, however long that takes: run by a loop of its
// own, so never twice at the same time.
const PACK = String.raw`
# A minute old: nothing is written to it any more.
file=$(ours | sort | awk -v now="$now" '$1 ~ /\.log$/ && now - $3 >= 60 { print $1; exit }')
[ -n "$file" ] || exit 0
if gzip "-$LOG_GZIP_LEVEL" -c "$file" > "$file.gz.part" && touch -r "$file" "$file.gz.part" 2> /dev/null; then
  mv "$file.gz.part" "$file.gz" && rm -f "$file"
else
  rm -f "$file.gz.part"
  # Not when it was removed meanwhile, for the limits.
  [ ! -e "$file" ] || say "could not compress $file"
fi
`.trim();

// Without news from tidy.sh for 10 minutes nothing is written any more: it is
// what keeps the files within their limits.
const VECTOR_CONFIG = String.raw`
data_dir: /run
sources:
  output:
    type: docker_logs
    include_containers: ["$LOG_NAME"]
  tidy:
    type: exec
    mode: scheduled
    scheduled: {exec_interval_secs: 5}
    command: [sh, -c, "sh /run/tidy.sh && touch /run/ready"]
    include_stderr: false
    decoding: {codec: json}
transforms:
  news:
    type: remap
    inputs: [tidy]
    source: '. = {"current": .current}'
  lines:
    type: remap
    inputs: [output]
    drop_on_abort: true
    source: |
      if .container_name != "$LOG_NAME" { abort }
      row, err = get_enrichment_table_record("state", {"key": "current"})
      if err == null {
        .file = row.value
      } else if to_unix_timestamp(now()) < $((started + 60)) {
        .file = "$first"
      } else {
        abort
      }
      # Pieces of at most 1 KB, so that counting them limits the bytes.
      file = .file
      . = map_values(chunks(string!(.message) + "\n", 1024)) -> |piece| {
        {"file": file, "message": piece}
      }
  # A flood of output cannot outrun tidy.sh: one file's size between two runs,
  # and as much again that was saved up before.
  calm:
    type: throttle
    inputs: [lines]
    threshold: $((LOG_SPLIT_MB * 1024))
    window_secs: 5
enrichment_tables:
  state:
    type: memory
    inputs: [news]
    ttl: 600
sinks:
  files:
    type: file
    inputs: [calm]
    path: "/logs/{{ file }}"
    idle_timeout_secs: 5
    encoding: {codec: text}
    framing: {method: bytes}
`.trim();

// The start of the container: one script, so that the compose file is all there
// is to keep. Its settings are in the environment.
export const LOG_SCRIPT = String.raw`
set -u
wait_for_disk() { echo "logs: $*; nothing is written, trying again in a minute" >&2; touch /run/ready; sleep 60 & wait; exit 1; }
trap 'exit 0' TERM
if [ "$LOG_SEPARATE_DISK" = true ]; then
  # Without the disk, the directory is an ordinary one on the system's own disk:
  # the one Docker uses too, or the one on which it has the same path as on the
  # host. (That path says nothing where Docker Desktop shares directories.)
  [ "$(stat -c %d /logs)" != "$(stat -c %d /etc/hostname)" ] || wait_for_disk "$LOG_HOST_DIR is not on a separate disk"
  awk '$5 == "/logs" { for (i = 7; $i != "-"; i++); print $(i + 1), $4 }' /proc/self/mountinfo | tail -n 1 > /run/mount
  read -r type path < /run/mount
  # A space and a backslash in a path are written as a number there.
  path=$(printf '%s' "$path" | sed 's/\\040/ /g; s/\\134/\\/g')
  case "$type $path" in
    fuse*|virtiofs*|9p*) ;;
    *" $LOG_HOST_DIR"|*"/@$LOG_HOST_DIR") wait_for_disk "$LOG_HOST_DIR is not on a separate disk" ;;
  esac
fi
(probe=$(mktemp /logs/.write-test.XXXXXX) && rm "$probe") 2> /dev/null || wait_for_disk "cannot write to $LOG_HOST_DIR"
export LOG_DIR=/logs LOG_STATE=/run/current LOG_MESSAGES=/proc/1/fd/2
cat > /run/tidy.sh <<'END'
${COMMON}
${TIDY}
END
cat > /run/pack.sh <<'END'
${COMMON}
${PACK}
END
sh /run/tidy.sh > /dev/null
read -r period first < /run/current
started=$(date +%s)
cat > /run/vector.yaml <<END
${VECTOR_CONFIG}
END
[ "$LOG_GZIP_LEVEL" -eq 0 ] || while sleep 5; do sh /run/pack.sh; done &
exec vector --config /run/vector.yaml
`.trim();

const PERIODS: Record<LogSplit, string> = {
  never: "always",
  hour: "%Y-%m-%d_%H",
  day: "%Y-%m-%d",
  month: "%Y-%m",
};

export const logPeriodOf = (text: string): LogSplit | null =>
  (Object.keys(PERIODS) as LogSplit[]).find((split) => PERIODS[split] === text) ?? null;

// A name from an imported file can hold anything a variable can. Its dollar
// signs stay, so that Docker fills the variable in.
const nameText = (name: string): string => `'${name.replace(/'/g, "''")}'`;

// A value as YAML text that compose takes literally.
export const composeText = (value: string): string =>
  `'${value.replace(/'/g, "''").replace(/\$/g, "$$$$")}'`;

// The limit on what the engine itself keeps, for every container: without one
// it keeps everything.
export const engineLogYaml = (engine: "docker" | "podman"): string[] => [
  "    logging:",
  `      driver: ${engine === "podman" ? "k8s-file" : "json-file"}`,
  "      options:",
  `        max-size: ${ENGINE_LOG_MB}m`,
  ...(engine === "podman" ? [] : [`        max-file: "${ENGINE_LOG_FILES}"`]),
];

// The service ``name`` that keeps the output of ``container``, a name that
// can have variables (${NAME}) in it: Docker allows no $ in the name itself.
export const logContainerYaml = (
  name: string,
  container: string,
  log: LogSettings
): string[] => {
  // The same path is the same text, for the check on the disk.
  const dir = log.dir.trim().replace(/(?<=[^/\\:])[/\\]+$/, "");
  return [
    `  ${name}:`,
    `    image: ${VECTOR_IMAGE}`,
    `    container_name: ${/[^\w.-]/.test(container) ? nameText(`${container}-logs`) : `${container}-logs`}`,
    "    restart: unless-stopped",
    "    # It can read every container through the Docker socket, so it gets no",
    "    # network and no rights it does not need.",
    "    network_mode: none",
    "    read_only: true",
    "    cap_drop: [ALL]",
    "    cap_add: [DAC_OVERRIDE]",
    "    security_opt: [no-new-privileges:true]",
    "    mem_limit: 256m",
    "    memswap_limit: 256m",
    "    tmpfs:",
    "      - /run:size=16m",
    ...engineLogYaml("docker"),
    "    # The server starts once its output is followed, or cannot be for now.",
    "    healthcheck:",
    "      test: [CMD, test, -e, /run/ready]",
    "      interval: 5s",
    "    environment:",
    `      LOG_NAME: ${nameText(container)}`,
    `      LOG_HOST_DIR: ${composeText(dir)}`,
    `      LOG_SEPARATE_DISK: "${log.separateDisk}"`,
    `      LOG_PERIOD: ${composeText(PERIODS[log.split])}`,
    `      LOG_SPLIT_MB: "${log.splitMb}"`,
    `      LOG_GZIP_LEVEL: "${log.gzipLevel}"`,
    `      LOG_KEEP_DAYS: "${log.keepDays}"`,
    `      LOG_MAX_TOTAL_MB: "${log.maxTotalMb}"`,
    "      VECTOR_LOG: warn",
    "    volumes:",
    "      - /var/run/docker.sock:/var/run/docker.sock:ro",
    `      - ${composeText(`${dir}:/logs`)}`,
    "    entrypoint: [/bin/sh, -c]",
    "    command:",
    "      - |",
    ...LOG_SCRIPT.replace(/\$/g, "$$$$")
      .split("\n")
      .map((line) => (line ? `        ${line}` : "")),
  ];
};
