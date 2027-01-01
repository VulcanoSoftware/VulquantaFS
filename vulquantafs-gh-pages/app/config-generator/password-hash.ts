import { argon2id } from "hash-wasm";
import { useEffect, useRef, useState } from "react";
import { UserConfig } from "./types";

// The same parameters as vulquantafs/passwords.py.
const ITERATIONS = 3;
const MEMORY_KIB = 64 * 1024;
const PARALLELISM = 4;

export const PASSWORD_PENDING = "(calculating the hash...)";

// A complete hash, as an imported config holds it; anything else is a password.
export const isPasswordHash = (value: string): boolean =>
  /^\$argon2id\$v=\d+\$m=\d+,t=\d+,p=\d+\$[A-Za-z0-9+/]+\$[A-Za-z0-9+/]+$/.test(value);

const hashPassword = (password: string): Promise<string> =>
  argon2id({
    password,
    salt: crypto.getRandomValues(new Uint8Array(16)),
    iterations: ITERATIONS,
    memorySize: MEMORY_KIB,
    parallelism: PARALLELISM,
    hashLength: 32,
    outputType: "encoded",
  });

const keyOf = (user: UserConfig) => JSON.stringify([user.username, user.password]);

const needsHash = (user: UserConfig) =>
  user.username.trim() !== "" && user.password !== "" && !isPasswordHash(user.password);

// The password of each user as it goes into the config. A hash takes a moment,
// so it is made once the typing stops; until then `pending` is true.
export const usePasswordHashes = (users: UserConfig[]) => {
  const [hashes, setHashes] = useState<Record<string, string>>({});
  const [failed, setFailed] = useState(false);
  const latest = useRef(hashes);
  latest.current = hashes;
  const wanted = JSON.stringify(users.filter(needsHash).map(keyOf));

  useEffect(() => {
    let stopped = false;
    const timer = setTimeout(async () => {
      const next: Record<string, string> = {};
      try {
        for (const key of JSON.parse(wanted) as string[]) {
          next[key] =
            latest.current[key] ?? (await hashPassword((JSON.parse(key) as string[])[1]));
          if (stopped) return;
        }
        setHashes(next);
        setFailed(false);
      } catch {
        if (!stopped) setFailed(true);
      }
    }, 400);
    return () => {
      stopped = true;
      clearTimeout(timer);
    };
  }, [wanted]);

  return {
    pending: users.some((user) => needsHash(user) && !(keyOf(user) in hashes)),
    failed,
    passwordFor: (user: UserConfig): string =>
      needsHash(user) ? (hashes[keyOf(user)] ?? PASSWORD_PENDING) : user.password,
  };
};
