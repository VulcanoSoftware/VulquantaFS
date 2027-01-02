"""The part of GitLab's REST API that the metadata stores use.

The same git objects as :mod:`tests.system.fake_github`, behind GitLab's own
rules: commits are made of file actions, a refused action refuses the whole
commit, listings come in pages, and most refusals are a 400 with a text.
"""

import base64
import itertools
import json
import re
import threading
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote

from tests.system.fake_github import GitObjects, Refused

NOT_ON_BRANCH = "You can only create or edit files when you are on a branch"
Answer = Tuple[int, Any, Dict[str, str]]


@dataclass
class Token:
    id: int
    value: str
    expires: Optional[date]
    scopes: List[str]
    created: date
    previous: Optional[int] = None
    revoked: bool = False

    def describe(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "name": "vulquantafs",
            "revoked": self.revoked,
            "created_at": f"{self.created}T08:00:00.000Z",
            "scopes": self.scopes,
            "active": not self.revoked,
            "expires_at": self.expires and self.expires.isoformat(),
        }


@dataclass
class FakeTokens:
    """Personal access tokens, as in GitLab's ``RotateService`` and
    ``AuthFinders``: rotating revokes the old token at once, and a rotate
    request with a revoked token revokes every descendant of it."""

    today: Callable[[], date] = lambda: datetime.now(timezone.utc).date()
    # The longest lifetime this server allows, and how it says so.
    max_days: int = 400
    refusal: str = "400 Bad request - Expiration date must be before {limit}"
    # Answers a rotate request instead of GitLab: (status, body).
    answer_instead: Optional[Tuple[int, Any]] = None
    # Called with "before" and "after" the rotation; may break the connection.
    on_rotate: Callable[[str], None] = lambda moment: None
    tokens: Dict[str, Token] = field(default_factory=dict)
    rotations: List[Dict[str, Any]] = field(default_factory=list)
    families_revoked: int = 0
    lock: Any = field(default_factory=threading.RLock)
    _ids: Any = field(default_factory=lambda: itertools.count(1))

    def add(
        self,
        value: str,
        days: Optional[int] = None,
        scopes: Tuple[str, ...] = ("api",),
        age: int = 300,
        previous: Optional[int] = None,
    ) -> Token:
        today = self.today()
        expires = None if days is None else today + timedelta(days=days)
        created = today - timedelta(days=age)
        token = Token(next(self._ids), value, expires, list(scopes), created, previous)
        self.tokens[value] = token
        return token

    @property
    def active(self) -> List[str]:
        with self.lock:
            return [v for v, t in self.tokens.items() if self._problem(t) is None]

    def _problem(self, token: Optional[Token]) -> Optional[dict]:
        if token is None:
            return {"message": "401 Unauthorized"}
        text = None
        if token.expires is not None and token.expires <= self.today():
            text = (
                "Token is expired. You can either do re-authorization or token refresh."
            )
        if token.revoked:
            text = "Token was revoked. You have to re-authorize from the user."
        if text is None:
            return None
        return {"error": "invalid_token", "error_description": text}

    def refuse(self, value: str) -> Optional[dict]:
        with self.lock:
            return self._problem(self.tokens.get(value))

    def handle(self, method: str, path: str, value: str, body: bytes) -> Answer:
        with self.lock:
            token = self.tokens.get(value)
            problem = self._problem(token)
            rotating = method == "POST" and path == "self/rotate"
            if problem is not None or token is None:
                if rotating and token is not None and token.revoked:
                    self.families_revoked += 1
                    self._revoke_descendants(token)
                return 401, problem, {}
            if method == "GET" and path == "self":
                return 200, token.describe(), {}
            if not rotating:
                return 404, {"error": "404 Not Found"}, {}
            if not {"api", "self_rotate"} & set(token.scopes):
                return 403, {"error": "insufficient_scope"}, {}
            self.rotations.append(json.loads(body) if body else {})
            if self.answer_instead is not None:
                return (*self.answer_instead, {})
            self.on_rotate("before")
            asked = self.rotations[-1].get("expires_at")
            days = (date.fromisoformat(asked) - self.today()).days if asked else 7
            if days > self.max_days:
                limit = self.today() + timedelta(days=self.max_days)
                return 400, {"message": self.refusal.format(limit=limit)}, {}
            token.revoked = True
            new = self.add(
                f"glpat-renewed-{token.id}-secret",
                days,
                tuple(token.scopes),
                age=0,
                previous=token.id,
            )
            self.on_rotate("after")
            return 200, {**new.describe(), "token": new.value}, {}

    def _revoke_descendants(self, token: Token) -> None:
        for other in self.tokens.values():
            if other.previous == token.id:
                other.revoked = True
                self._revoke_descendants(other)


class FakeGitlab(GitObjects):
    def handle(self, method: str, target: str, body: bytes) -> Answer:
        """``target`` is what follows the project in the URL, still quoted."""
        path, _, query = target.partition("?")
        args = {k: v[0] for k, v in parse_qs(query).items()}
        data = json.loads(body) if body else {}
        try:
            with self.lock:
                status, answer = self._route(method, path, args, data)
        except Refused as ex:
            return ex.status, {"message": str(ex)}, {}
        if not isinstance(answer, list):
            return status, answer, {}
        size, page = int(args.get("per_page", 20)), int(args.get("page", 1))
        headers = {"X-Page": str(page), "X-Per-Page": str(size)}
        headers["X-Next-Page"] = str(page + 1) if len(answer) > page * size else ""
        if path == "/repository/tree":  # commits are not counted
            headers["X-Total-Pages"] = str(max(1, -(-len(answer) // size)))
        return status, answer[(page - 1) * size : page * size], headers

    def _route(self, method: str, path: str, args: dict, data: dict):
        if path == "":
            return 200, {
                "id": 1,
                "default_branch": next(iter(self.refs), None),
                "created_at": "2024-01-01T00:00:00.000Z",
                "last_activity_at": "2024-01-01T00:00:00.000Z",
            }
        kind, _, rest = path.removeprefix("/repository/").partition("/")
        name = unquote(rest)
        if kind == "branches" and method == "POST":
            if data["branch"] in self.refs:
                raise Refused(400, "Branch already exists")
            self.refs[data["branch"]] = self._commit_of(data["ref"], 400)
            return 201, self._branch_json(data["branch"])
        if kind == "branches":
            if name not in self.refs:
                raise Refused(404, "404 Branch Not Found")
            if method == "DELETE":
                del self.refs[name]
                return 204, None
            return 200, self._branch_json(name)
        if kind == "tree":
            return 200, self._list(args)
        if kind == "commits" and method == "POST":
            sha = self._apply(data, data["actions"])
            return 201, self._commit_json(sha)
        if kind == "commits" and name:
            return 200, self._commit_json(self._commit_of(name))
        if kind == "commits":
            return 200, self._history(args)
        if kind == "blobs":
            if name not in self.blobs:
                raise Refused(404, "404 Blob Not Found")
            blob = self.blobs[name]
            content = base64.b64encode(blob).decode()
            return 200, {"size": len(blob), "encoding": "base64", "content": content}
        if kind == "compare":
            return 200, self._compare(args["from"], args["to"])
        if kind == "files":
            return self._file(method, name, args, data)
        raise Refused(404, f"404 Not Found ({method} {path})")

    # -- reading -----------------------------------------------------------

    def _commit_of(self, ref: str, status: int = 404) -> str:
        try:
            return self._resolve(ref)
        except Refused:
            raise Refused(status, "404 Commit Not Found") from None

    def _commit_json(self, sha: str) -> dict:
        commit = self.commits[sha]
        date = commit["date"].replace("Z", ".000+00:00")
        return {
            "id": sha,
            "message": commit["message"],
            "title": commit["message"].split("\n", 1)[0],
            "parent_ids": commit["parents"],
            "committed_date": date,
            "created_at": date,
        }

    def _branch_json(self, name: str) -> dict:
        return {"name": name, "commit": self._commit_json(self.refs[name])}

    def _list(self, args: dict) -> List[dict]:
        path = args.get("path", "").strip("/")
        try:
            kind, sha = self._find(args.get("ref", "main"), path)
        except Refused:
            raise Refused(404, "404 Tree Not Found") from None
        if kind != "tree":
            raise Refused(404, "404 Tree Not Found")
        prefix = f"{path}/" if path else ""
        return [
            {
                "id": e["sha"],
                "name": e["path"].rsplit("/", 1)[-1],
                "type": e["type"],
                "path": prefix + e["path"],
                "mode": e["mode"],
            }
            for e in self._walk(sha, args.get("recursive") == "true")
        ]

    def _history(self, args: dict) -> List[dict]:
        sha: Optional[str] = self._commit_of(args.get("ref_name", "main"))
        path, found = args.get("path"), []

        def at(commit: Optional[str]):
            if commit is None or path is None:
                return commit
            try:
                return self._find(commit, path)
            except Refused:
                return None

        while sha:
            parent = next(iter(self.commits[sha]["parents"]), None)
            if at(sha) != at(parent):
                found.append(self._commit_json(sha))
            sha = parent
        return found

    def _compare(self, old: str, new: str) -> dict:
        def files(ref: str) -> Dict[str, str]:
            tree = self._walk(self._tree_of(self._commit_of(ref)), True)
            return {e["path"]: e["sha"] for e in tree if e["type"] == "blob"}

        before, after = files(old), files(new)
        return {
            "diffs": [
                {"old_path": p, "new_path": p, "renamed_file": False}
                for p in sorted(before.keys() | after.keys())
                if before.get(p) != after.get(p)
            ]
        }

    # -- writing -----------------------------------------------------------

    def _apply(self, data: dict, actions: List[dict]) -> str:
        """One commit, or none at all when one of its actions is refused."""
        branch = data["branch"]
        head = self.refs.get(branch)
        if head is None and self.refs:
            raise Refused(400, NOT_ON_BRANCH)
        if data.get("start_sha"):
            if head is not None and not data.get("force"):
                raise Refused(400, f"A branch called '{branch}' already exists.")
            head = self._commit_of(data["start_sha"], 400)
        start = self.commits[head]["tree"] if head else None
        root = start
        for action in actions:
            path = action["file_path"]
            if not path or re.search(r"(^|/)(\.\.?|\.git)?(/|$)", path):
                raise Refused(400, f"invalid path: {path!r}")
            there = self._blob_at(root, path)
            if action["action"] == "create" and there:
                raise Refused(400, "A file with this name already exists")
            if action["action"] != "create" and not there:
                raise Refused(400, "A file with this name doesn't exist")
            entry = None
            if action["action"] != "delete":
                content = action["content"].encode()
                if action.get("encoding") == "base64":
                    content = base64.b64decode(content)
                self._check_place(root, path)
                entry = ("100644", "blob", self._blob(content))
            root = self._with(root, path.split("/"), entry)
        self.refs[branch] = self._commit(
            data["commit_message"], root or self._tree({}), [head] if head else []
        )
        return self.refs[branch]

    def _blob_at(self, root: Optional[str], path: str) -> Optional[str]:
        if root is None:
            return None
        try:
            kind, sha = self._find(root, path)
        except Refused:
            return None
        return sha if kind == "blob" else None

    def _check_place(self, root: Optional[str], path: str) -> None:
        """A file cannot stand where a folder is, nor below another file."""
        parts = path.split("/")
        for end in range(1, len(parts)):
            if self._blob_at(root, "/".join(parts[:end])):
                raise Refused(400, "A file with this name already exists")
        if root is not None:
            try:
                kind, _ = self._find(root, path)
            except Refused:
                return
            if kind == "tree":
                raise Refused(400, "A directory with this name already exists")

    def _file(self, method: str, path: str, args: dict, data: dict):
        if method == "GET":
            root = self._tree_of(self._commit_of(args["ref"]))
            sha = self._blob_at(root, path)
            if sha is None:
                raise Refused(404, "404 File Not Found")
            content = base64.b64encode(self.blobs[sha]).decode()
            return 200, {
                "file_path": path,
                "blob_id": sha,
                "encoding": "base64",
                "content": content,
            }
        if method == "PUT" and data["branch"] in self.refs:
            there = self._blob_at(self._tree_of(data["branch"]), path)
            if there and self.blobs[there] == data["content"].encode():
                # Not so for an action of a commit, which may change nothing.
                raise Refused(400, "The file has not changed")
        action = {"POST": "create", "PUT": "update", "DELETE": "delete"}[method]
        self._apply(data, [{**data, "action": action, "file_path": path}])
        if method == "DELETE":
            return 204, None
        return 201 if method == "POST" else 200, {
            "file_path": path,
            "branch": data["branch"],
        }
