"""The part of GitHub's REST API that the metadata stores use.

A real git object model (blobs, trees, commits, refs) behind plain HTTP, so
PyGithub runs unchanged. It lives outside the server process: what was
committed survives a server that is killed.
"""

import base64
import binascii
import hashlib
import json
import re
import threading
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote

Tree = Dict[str, Tuple[str, str, str]]  # name -> (mode, type, sha)


class Refused(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class GitObjects:
    """Blobs, trees, commits and branches of one repository."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.blobs: Dict[str, bytes] = {}
        self.trees: Dict[str, Tree] = {}
        self.commits: Dict[str, dict] = {}
        self.refs: Dict[str, str] = {}

    # -- objects -----------------------------------------------------------

    def _blob(self, data: bytes) -> str:
        sha = hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()
        self.blobs[sha] = data
        return sha

    def _tree(self, tree: Tree) -> str:
        sha = hashlib.sha1(json.dumps(sorted(tree.items())).encode()).hexdigest()
        self.trees[sha] = tree
        return sha

    def _commit(self, message: str, tree: str, parents: List[str]) -> str:
        body: Dict[str, Any] = {
            "message": message,
            "tree": tree,
            "parents": parents,
            "date": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "n": len(self.commits),
        }
        sha = hashlib.sha1(json.dumps(body).encode()).hexdigest()
        self.commits[sha] = body
        return sha

    def _with(self, tree_sha: Optional[str], path: List[str], entry) -> Optional[str]:
        """``tree_sha`` with one path replaced; ``None`` once it is empty."""
        tree = dict(self.trees[tree_sha]) if tree_sha else {}
        name = path[0]
        if len(path) > 1:
            below = tree.get(name)
            sub = below[2] if below and below[1] == "tree" else None
            new = self._with(sub, path[1:], entry)
            entry = ("040000", "tree", new) if new else None
        if entry is None:
            tree.pop(name, None)
        else:
            tree[name] = entry
        return self._tree(tree) if tree else None

    def _walk(self, tree_sha: str, recursive: bool, prefix: str = "") -> List[dict]:
        out: List[dict] = []
        for name, (mode, kind, sha) in sorted(self.trees[tree_sha].items()):
            item: Dict[str, Any] = {
                "path": prefix + name,
                "mode": mode,
                "type": kind,
                "sha": sha,
            }
            if kind == "blob":
                item["size"] = len(self.blobs[sha])
            out.append(item)
            if recursive and kind == "tree":
                out += self._walk(sha, True, f"{prefix}{name}/")
        return out

    def _resolve(self, ref: str) -> str:
        """The commit a branch name, ref or sha stands for."""
        ref = ref.removeprefix("refs/").removeprefix("heads/")
        if ref in self.refs:
            return self.refs[ref]
        if ref in self.commits:
            return ref
        raise Refused(404, "Not Found")

    def _tree_of(self, ref: str) -> str:
        if ref in self.trees:
            return ref
        return self.commits[self._resolve(ref)]["tree"]

    def _find(self, ref: str, path: str) -> Tuple[str, str]:
        kind, sha = "tree", self._tree_of(ref)
        for name in filter(None, path.split("/")):
            entry = self.trees[sha].get(name) if kind == "tree" else None
            if entry is None:
                raise Refused(404, "Not Found")
            kind, sha = entry[1], entry[2]
        return kind, sha

    def paths(self, branch: str = "main") -> List[str]:
        with self.lock:
            if branch not in self.refs:
                return []
            tree = self._tree_of(branch)
            return [e["path"] for e in self._walk(tree, True) if e["type"] == "blob"]


class FakeGithub(GitObjects):

    def _commit_json(self, url: str, sha: str) -> dict:
        commit = self.commits[sha]
        who = {"name": "x", "email": "x@example.com", "date": commit["date"]}
        inner = {
            "message": commit["message"],
            "author": who,
            "committer": who,
            "tree": {"sha": commit["tree"], "url": f"{url}/git/trees/{commit['tree']}"},
        }
        return {
            "sha": sha,
            "url": f"{url}/git/commits/{sha}",
            "parents": [
                {"sha": p, "url": f"{url}/git/commits/{p}"} for p in commit["parents"]
            ],
            "commit": inner,
            **inner,
        }

    def _ref_json(self, url: str, branch: str) -> dict:
        if branch not in self.refs:
            raise Refused(404, "Not Found")
        return {
            "ref": f"refs/heads/{branch}",
            "url": f"{url}/git/refs/heads/{branch}",
            "object": {"type": "commit", "sha": self.refs[branch], "url": ""},
        }

    def _content_json(self, url: str, path: str, kind: str, sha: str) -> dict:
        kind = {"blob": "file", "tree": "dir"}[kind]
        name = path.rsplit("/", 1)[-1]
        out: Dict[str, Any] = {"path": path, "name": name, "type": kind, "sha": sha}
        out["url"] = f"{url}/contents/{path}"
        out["size"] = len(self.blobs[sha]) if kind == "file" else 0
        return out

    def handle(
        self, method: str, target: str, body: bytes, base: str
    ) -> Tuple[int, Any]:
        path, _, query = target.partition("?")
        args = {k: v[0] for k, v in parse_qs(query).items()}
        match = re.match(r"/repos/([^/]+/[^/]+)(/.*)?$", path)
        if match is None:
            return 404, {"message": "Not Found"}
        url = f"{base}/repos/{match[1]}"
        try:
            with self.lock:
                return self._route(
                    method,
                    unquote(match[2] or ""),
                    args,
                    json.loads(body) if body else {},
                    url,
                    match[1],
                )
        except Refused as ex:
            return ex.status, {"message": str(ex)}

    def _route(self, method, path, args, data, url, repo) -> Tuple[int, Any]:
        if path == "":
            owner, name = repo.split("/")
            return 200, {
                "id": 1,
                "name": name,
                "full_name": repo,
                "url": url,
                "owner": {"login": owner},
                "default_branch": "main",
            }
        if m := re.match(r"/git/refs?/heads/(.+)", path):
            if method == "PATCH":
                sha, old = data["sha"], self.refs.get(m[1])
                if old is None or sha not in self.commits:
                    raise Refused(422, "Reference does not exist")
                if not data.get("force") and not self._is_ancestor(old, sha):
                    raise Refused(422, "Update is not a fast forward")
                self.refs[m[1]] = sha
            return 200, self._ref_json(url, m[1])
        if path == "/git/refs" and method == "POST":
            branch = data["ref"].removeprefix("refs/heads/")
            if branch in self.refs:
                raise Refused(422, "Reference already exists")
            self.refs[branch] = data["sha"]
            return 201, self._ref_json(url, branch)
        if m := re.match(r"/branches/(.+)", path):
            sha = self._ref_json(url, m[1])["object"]["sha"]
            return 200, {"name": m[1], "commit": self._commit_json(url, sha)}
        if path == "/git/commits" and method == "POST":
            sha = self._commit(data["message"], data["tree"], data.get("parents", []))
            return 201, self._commit_json(url, sha)
        if m := re.match(r"/git/commits/(\w+)$", path):
            return 200, self._commit_json(url, self._resolve(m[1]))
        if path == "/git/trees" and method == "POST":
            return 201, self._create_tree(url, data)
        if m := re.match(r"/git/trees/(.+)", path):
            sha = self._tree_of(m[1])
            entries = self._walk(sha, bool(args.get("recursive")))
            return 200, {"sha": sha, "url": url, "tree": entries, "truncated": False}
        if m := re.match(r"/git/blobs/(\w+)$", path):
            if m[1] not in self.blobs:
                raise Refused(404, "Not Found")
            blob = self.blobs[m[1]]
            return 200, {
                "sha": m[1],
                "size": len(blob),
                "encoding": "base64",
                "content": base64.b64encode(blob).decode(),
                "url": url,
            }
        if path == "/commits":
            return 200, self._history(args, url)
        if m := re.match(r"/compare/(\w+)\.\.\.(\w+)$", path):
            return 200, self._compare(m[1], m[2], url)
        if m := re.match(r"/contents(?:/(.*))?$", path):
            return self._contents(method, m[1] or "", args, data, url)
        raise Refused(404, f"not part of the fake: {method} {path}")

    def _is_ancestor(self, old: str, new: str) -> bool:
        pending, seen = [new], set()
        while pending:
            sha = pending.pop()
            if sha == old:
                return True
            if sha not in seen:
                seen.add(sha)
                pending += self.commits[sha]["parents"]
        return False

    def _create_tree(self, url: str, data: dict) -> dict:
        base = data.get("base_tree")
        root: Optional[str] = self._tree_of(base) if base else None
        for item in data["tree"]:
            if root and "content" not in item and item.get("sha") is None:
                try:
                    self._find(root, item["path"])
                except Refused:
                    # The whole request, as GitHub does.
                    raise Refused(422, "GitRPC::BadObjectState") from None
        for item in data["tree"]:
            if "content" in item:
                entry: Any = (
                    item["mode"],
                    "blob",
                    self._blob(item["content"].encode()),
                )
            elif item.get("sha") is None:
                entry = None
            else:
                entry = (item["mode"], item["type"], item["sha"])
            root = self._with(root, item["path"].split("/"), entry)
        sha = root or self._tree({})
        return {
            "sha": sha,
            "url": f"{url}/git/trees/{sha}",
            "tree": self._walk(sha, False),
            "truncated": False,
        }

    def _history(self, args: dict, url: str) -> List[dict]:
        sha: Optional[str] = self._resolve(args.get("sha", "main"))
        found: List[str] = []
        path = args.get("path")

        def at(commit: str):
            if path is None:
                return commit
            try:
                return self._find(commit, path)
            except Refused:
                return None

        while sha:
            parent = next(iter(self.commits[sha]["parents"]), None)
            if path is None or at(sha) != (at(parent) if parent else None):
                found.append(sha)
            sha = parent
        size, page = int(args.get("per_page", 30)), int(args.get("page", 1))
        return [
            self._commit_json(url, s) for s in found[(page - 1) * size : page * size]
        ]

    def _compare(self, base: str, head: str, url: str) -> dict:
        def files(ref):
            tree = self._walk(self._tree_of(ref), True)
            return {e["path"]: e["sha"] for e in tree if e["type"] == "blob"}

        old, new = files(base), files(head)
        changed = [
            {
                "filename": p,
                "sha": new.get(p, ""),
                "status": "removed" if p not in new else "modified",
            }
            for p in sorted(old.keys() | new.keys())
            if old.get(p) != new.get(p)
        ]
        return {"url": url, "files": changed[:300], "commits": [], "status": "ahead"}

    def _contents(self, method, path, args, data, url) -> Tuple[int, Any]:
        if method == "GET":
            kind, sha = self._find(args.get("ref", "main"), path)
            if kind == "tree":
                return 200, [
                    self._content_json(
                        url, f"{path}/{e['path']}".strip("/"), e["type"], e["sha"]
                    )
                    for e in self._walk(sha, False)
                ]
            out = self._content_json(url, path, kind, sha)
            out["encoding"] = "base64"
            out["content"] = base64.b64encode(self.blobs[sha]).decode()
            return 200, out
        branch = data.get("branch") or args.get("branch") or "main"
        head = self.refs.get(branch)
        try:
            current: Optional[str] = self._find(branch, path)[1] if head else None
        except Refused:
            current = None
        given = data.get("sha") or args.get("sha")
        if method == "PUT" and current and not given:
            raise Refused(422, 'Invalid request.\n\n"sha" wasn\'t supplied.')
        if given and current != given:
            raise Refused(409, f"{path} does not match {given}")
        entry: Any = None
        if method == "PUT":
            try:
                blob = base64.b64decode(data["content"])
            except binascii.Error as ex:
                raise Refused(422, "content is not valid Base64") from ex
            entry = ("100644", "blob", self._blob(blob))
        base = self.commits[head]["tree"] if head else None
        root = self._with(base, path.split("/"), entry) or self._tree({})
        message = data.get("message") or args.get("message") or ""
        sha = self._commit(message, root, [head] if head else [])
        self.refs[branch] = sha
        return 200 if current else 201, {
            "content": (
                self._content_json(url, path, "blob", entry[2]) if entry else None
            ),
            "commit": self._commit_json(url, sha),
        }
