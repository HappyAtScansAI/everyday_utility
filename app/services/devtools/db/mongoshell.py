"""Parser for mongosh-style queries and relaxed JSON — pure Python, no eval/exec.

``parse_shell('db.orders.find({status: "open"}, {_id: 0}).sort({created_at: -1}).limit(20)')`` returns a request
dict ``{collection, op, filter, projection, sort, skip, limit, pipeline, field, documents, update, options, …}``.

Values accept the relaxed syntax people paste from the shell: unquoted keys, 'single quotes', trailing commas,
comments, ObjectId("…"), ISODate("…"), new Date(…), NumberLong(…), NumberInt(…), NumberDecimal("…"), UUID("…"),
Timestamp(t, i), /regex/flags, true/false/null/undefined. BSON types come from ``bson`` (shipped with pymongo),
imported only when such a value appears.
"""

from __future__ import annotations

import datetime as _dt
import re

READ_OPS = {"find", "find_one", "aggregate", "count_documents", "estimated_document_count", "distinct",
            "list_collections", "list_indexes"}
WRITE_OPS = {"insert_one", "insert_many", "update_one", "update_many", "delete_one", "delete_many", "replace_one",
             "create_index", "drop_index"}
_SHELL_OPS = {
    "find": "find", "findOne": "find_one", "aggregate": "aggregate", "countDocuments": "count_documents",
    "count": "count_documents", "estimatedDocumentCount": "estimated_document_count", "distinct": "distinct",
    "getIndexes": "list_indexes", "insertOne": "insert_one", "insertMany": "insert_many", "insert": "insert_many",
    "updateOne": "update_one", "updateMany": "update_many", "deleteOne": "delete_one", "deleteMany": "delete_many",
    "replaceOne": "replace_one", "createIndex": "create_index", "dropIndex": "drop_index",
}
_NEVER = {"drop", "dropDatabase", "remove", "renameCollection", "findOneAndUpdate", "findOneAndDelete",
          "findOneAndReplace", "bulkWrite", "mapReduce", "dropIndexes"}


MAX_TIME_MS = 600_000  # same ceiling as the console's timeout setting


class MongoParseError(ValueError):
    pass


def _bson():
    try:
        import bson  # noqa: PLC0415 - optional dependency (pymongo)
        from bson.regex import Regex  # noqa: PLC0415
        from bson.int64 import Int64  # noqa: PLC0415
        from bson.decimal128 import Decimal128  # noqa: PLC0415
        from bson.timestamp import Timestamp  # noqa: PLC0415
        return bson, Regex, Int64, Decimal128, Timestamp
    except ImportError as e:  # pragma: no cover - checked by the router first
        raise MongoParseError("pip install -r requirements.txt (pymongo missing)") from e


def parse_date(value) -> _dt.datetime:
    if value is None:
        return _dt.datetime.now(_dt.timezone.utc)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return _dt.datetime.fromtimestamp(value / 1000, _dt.timezone.utc)
    s = str(value).strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        s += "T00:00:00"
    s = s.replace(" ", "T", 1) if re.match(r"\d{4}-\d{2}-\d{2} \d", s) else s
    if s.endswith("Z") or s.endswith("z"):
        s = s[:-1] + "+00:00"
    try:
        d = _dt.datetime.fromisoformat(s)
    except ValueError as e:
        raise MongoParseError(f"not an ISO date: {str(value)[:40]}") from e
    return d if d.tzinfo else d.replace(tzinfo=_dt.timezone.utc)


class _Parser:
    def __init__(self, text: str):
        self.s = text
        self.i = 0

    # ------------------------------------------------------------ lexing helpers
    def err(self, msg: str):
        line = self.s.count("\n", 0, self.i) + 1
        col = self.i - (self.s.rfind("\n", 0, self.i) + 1) + 1
        near = self.s[self.i:self.i + 20].replace("\n", " ")
        raise MongoParseError(f"{msg} at line {line}, column {col}" + (f" (near “{near}”)" if near.strip() else ""))

    def ws(self):
        s, n = self.s, len(self.s)
        while self.i < n:
            c = s[self.i]
            if c.isspace():
                self.i += 1
            elif s.startswith("//", self.i):
                j = s.find("\n", self.i)
                self.i = n if j < 0 else j
            elif s.startswith("/*", self.i):
                j = s.find("*/", self.i + 2)
                self.i = n if j < 0 else j + 2
            else:
                break

    def peek(self) -> str:
        self.ws()
        return self.s[self.i:self.i + 1]

    def eat(self, ch: str) -> bool:
        if self.peek() == ch:
            self.i += 1
            return True
        return False

    def expect(self, ch: str):
        if not self.eat(ch):
            self.err(f"expected “{ch}”")

    def ident(self) -> str | None:
        self.ws()
        m = re.compile(r"[A-Za-z_$][\w$]*").match(self.s, self.i)
        if not m:
            return None
        self.i = m.end()
        return m.group(0)

    def string(self) -> str:
        q = self.s[self.i]
        self.i += 1
        out = []
        while self.i < len(self.s):
            c = self.s[self.i]
            if c == "\\":
                nxt = self.s[self.i + 1:self.i + 2]
                if nxt == "u":
                    hexs = self.s[self.i + 2:self.i + 6]
                    try:
                        out.append(chr(int(hexs, 16)))
                    except ValueError:
                        self.err("bad \\u escape")
                    self.i += 6
                    continue
                out.append({"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "0": "\0"}.get(nxt, nxt))
                self.i += 2
                continue
            if c == q:
                self.i += 1
                return "".join(out)
            if c == "\n":
                self.err("unterminated string")
            out.append(c)
            self.i += 1
        self.err("unterminated string")

    def number(self):
        m = re.compile(r"-?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?").match(self.s, self.i)
        if not m:
            self.err("expected a value")
        self.i = m.end()
        t = m.group(0)
        if re.fullmatch(r"-?\d+", t):
            return int(t)
        return float(t)

    def regex(self):
        j, in_class = self.i + 1, False
        while j < len(self.s):
            c = self.s[j]
            if c == "\\":
                j += 2
                continue
            if c == "[":
                in_class = True
            elif c == "]":
                in_class = False
            elif c == "/" and not in_class:
                break
            elif c == "\n":
                self.err("unterminated regex")
            j += 1
        else:
            self.err("unterminated regex")
        pattern = self.s[self.i + 1:j]
        m = re.compile(r"[a-z]*").match(self.s, j + 1)
        self.i = m.end()
        _, Regex, *_ = _bson()
        return Regex(pattern, m.group(0))

    # ------------------------------------------------------------ values
    def value(self):
        c = self.peek()
        if not c:
            self.err("unexpected end of input")
        if c == "{":
            return self.obj()
        if c == "[":
            return self.arr()
        if c in "'\"":
            return self.string()
        if c == "/":
            return self.regex()
        if c == "-" or c == "." or c.isdigit():
            return self.number()
        name = self.ident()
        if name is None:
            self.err("expected a value")
        if name == "new":
            name = self.ident() or self.err("expected a constructor after “new”")
        if name in ("true", "false"):
            return name == "true"
        if name in ("null", "undefined"):
            return None
        if name in ("Infinity", "NaN"):
            return float("inf") if name == "Infinity" else float("nan")
        if self.peek() == "(":
            return self.call(name)
        if name in ("MinKey", "MaxKey"):
            return self.call_const(name)
        self.err(f"unknown name “{name}” (quote strings, e.g. \"{name}\")")

    def call_args(self) -> list:
        self.expect("(")
        args = []
        while not self.eat(")"):
            args.append(self.value())
            if not self.eat(","):
                self.expect(")")
                break
        return args

    def call_const(self, name):
        from bson.max_key import MaxKey  # noqa: PLC0415
        from bson.min_key import MinKey  # noqa: PLC0415
        return MinKey() if name == "MinKey" else MaxKey()

    def call(self, name: str):
        args = self.call_args()
        a0 = args[0] if args else None
        bson, Regex, Int64, Decimal128, Timestamp = _bson()
        try:
            if name in ("ObjectId", "ObjectID"):
                return bson.ObjectId(a0) if a0 is not None else bson.ObjectId()
            if name in ("ISODate", "Date"):
                return parse_date(a0)
            if name in ("NumberLong", "Long"):
                return Int64(int(a0 or 0))
            if name in ("NumberInt", "Int32"):
                return int(a0 or 0)
            if name in ("NumberDecimal", "Decimal128"):
                return Decimal128(str(a0 if a0 is not None else "0"))
            if name in ("NumberDouble", "Double"):
                return float(a0 or 0)
            if name == "UUID":
                import uuid as _uuid  # noqa: PLC0415
                from bson.binary import Binary, UuidRepresentation  # noqa: PLC0415
                return Binary.from_uuid(_uuid.UUID(str(a0)) if a0 else _uuid.uuid4(), UuidRepresentation.STANDARD)
            if name == "Timestamp":
                return Timestamp(int(args[0]), int(args[1]) if len(args) > 1 else 0)
            if name == "RegExp":
                return Regex(str(a0), str(args[1]) if len(args) > 1 else "")
        except MongoParseError:
            raise
        except Exception as e:  # noqa: BLE001 - bad constructor argument
            self.err(f"{name}(…): {e}")
        self.err(f"unsupported function {name}()")

    def obj(self) -> dict:
        self.expect("{")
        out = {}
        while not self.eat("}"):
            c = self.peek()
            if not c:
                self.err("unexpected end of input — missing “}”")
            if c in "'\"":
                key = self.string()
            elif c.isdigit() or c == "-":
                key = str(self.number())
            else:
                key = self.ident()
                if key is None:
                    self.err("expected a key")
                # dotted keys written unquoted: a.b: 1
                while self.s[self.i:self.i + 1] == "." :
                    self.i += 1
                    key += "." + (self.ident() or self.err("expected a key"))
            self.expect(":")
            out[key] = self.value()
            if not self.eat(","):
                self.expect("}")
                break
        return out

    def arr(self) -> list:
        self.expect("[")
        out = []
        while not self.eat("]"):
            out.append(self.value())
            if not self.eat(","):
                self.expect("]")
                break
        return out

    def end(self):
        self.eat(";")
        if self.peek():
            self.err("unexpected text after the query")


def parse_value(text: str, what: str = "value"):
    """Relaxed JSON / shell value (empty text -> None)."""
    if not (text or "").strip():
        return None
    p = _Parser(text)
    try:
        v = p.value()
        p.end()
    except MongoParseError as e:
        raise MongoParseError(f"{what}: {e}") from None
    except (IndexError, ValueError, TypeError, OverflowError) as e:  # defensive: never a 500 for odd input
        raise MongoParseError(f"{what}: could not parse ({e.__class__.__name__}) — check brackets and quotes") from None
    return v


def _need_dict(v, what):
    if v is None:
        return {}
    if not isinstance(v, dict):
        raise MongoParseError(f"{what} must be an object {{…}}")
    return v


def parse_shell(text: str) -> dict:
    try:
        return _parse_shell(text)
    except MongoParseError:
        raise
    except (IndexError, ValueError, TypeError, OverflowError) as e:  # e.g. .limit("x"); never a 500 for odd input
        raise MongoParseError(f"could not parse the query ({e.__class__.__name__}: {str(e)[:120]}) — check brackets, "
                              "quotes and arguments") from None


def _parse_shell(text: str) -> dict:
    p = _Parser(text.strip())
    head = p.ident()
    if head == "show":
        what = p.ident()
        p.end()
        if what in ("collections", "tables"):
            return {"op": "list_collections"}
        if what in ("dbs", "databases"):
            return {"op": "list_databases"}
        p.err("only “show collections” and “show dbs” are supported")
    if head != "db":
        p.err("start with db.<collection>.<method>(…) or db.getCollection(\"name\")…")
    segs: list[str] = []
    collection = None
    method = None
    if p.eat("["):  # db["my-coll"].find(…)
        collection = p.value()
        if not isinstance(collection, str):
            p.err("db[…] takes the collection name as a string")
        p.expect("]")
    p.expect(".")
    while True:
        name = p.ident()
        if name is None:
            p.err("expected a collection or method name")
        if p.peek() == "(":
            if name == "getCollection" and not segs and collection is None:
                args = p.call_args()
                if len(args) != 1 or not isinstance(args[0], str):
                    p.err("getCollection takes the collection name")
                collection = args[0]
                p.expect(".")
                continue
            if name == "getCollectionNames" and not segs and collection is None:
                p.call_args()
                p.end()
                return {"op": "list_collections"}
            method = name
            break
        segs.append(name)
        p.expect(".")
    if collection is None:
        if not segs:
            p.err("missing collection name")
        collection = ".".join(segs)
    elif segs:
        p.err("unexpected name after the collection")
    if method in _NEVER:
        raise MongoParseError(f"{method}() is not available in this console")
    if method not in _SHELL_OPS:
        raise MongoParseError(f"unsupported method {method}() — use find, findOne, aggregate, countDocuments, "
                              "estimatedDocumentCount, distinct, getIndexes (+ insert/update/delete with Allow writes)")
    op = _SHELL_OPS[method]
    args = p.call_args()
    req: dict = {"collection": collection, "op": op}

    def arg(i, default=None):
        return args[i] if len(args) > i else default

    if op in ("find", "find_one"):
        req["filter"] = _need_dict(arg(0), "filter")
        req["projection"] = _need_dict(arg(1), "projection") or None
    elif op == "aggregate":
        if args and isinstance(args[0], list):
            req["pipeline"] = args[0]
            if isinstance(arg(1), dict):
                req["options"] = arg(1)
        else:
            req["pipeline"] = list(args)  # old style aggregate(stage1, stage2, …)
    elif op == "count_documents":
        req["filter"] = _need_dict(arg(0), "filter")
    elif op == "distinct":
        if not isinstance(arg(0), str):
            raise MongoParseError("distinct(\"field\", filter)")
        req["field"] = arg(0)
        req["filter"] = _need_dict(arg(1), "filter")
    elif op == "insert_one":
        req["documents"] = [_need_dict(arg(0), "document")]
    elif op == "insert_many":
        docs = arg(0)
        req["documents"] = docs if isinstance(docs, list) else [_need_dict(docs, "document")]
    elif op in ("update_one", "update_many", "replace_one"):
        req["filter"] = _need_dict(arg(0), "filter")
        upd = arg(1)
        if not isinstance(upd, (dict, list)):
            raise MongoParseError(f"{method}(filter, update) needs an update document or pipeline")
        req["update"] = upd
        req["options"] = _need_dict(arg(2), "options")
    elif op in ("delete_one", "delete_many"):
        req["filter"] = _need_dict(arg(0), "filter")
    elif op == "create_index":
        req["keys"] = _need_dict(arg(0), "keys")
        req["options"] = _need_dict(arg(1), "options")
    elif op == "drop_index":
        if arg(0) is None:
            raise MongoParseError("dropIndex(\"name\")")
        req["index"] = arg(0)

    # cursor chain: .sort() .limit() .skip() .projection() .hint() .explain() .count() …
    while p.eat("."):
        name = p.ident() or p.err("expected a method name")
        cargs = p.call_args()
        c0 = cargs[0] if cargs else None
        if name == "sort" and op in ("find", "find_one"):
            req["sort"] = _need_dict(c0, "sort")
        elif name == "limit" and op in ("find", "find_one"):
            req["limit"] = int(c0 or 0)
        elif name == "skip" and op in ("find", "find_one"):
            req["skip"] = int(c0 or 0)
        elif name in ("projection", "project") and op in ("find", "find_one"):
            req["projection"] = _need_dict(c0, "projection")
        elif name == "hint" and op in ("find", "aggregate", "count_documents"):
            req["hint"] = c0
        elif name == "maxTimeMS":
            ms = int(c0 or 0)
            if ms <= 0:
                raise MongoParseError(".maxTimeMS(n) needs a positive number of milliseconds")
            req["max_time_ms"] = min(ms, MAX_TIME_MS)
        elif name == "explain":
            req["explain"] = True
        elif name in ("count", "itcount", "size") and op == "find":
            req["op"] = "count_documents"
            for k in ("projection", "sort"):
                req.pop(k, None)
        elif name in ("pretty", "toArray", "batchSize", "allowDiskUse", "comment", "readPref", "collation"):
            if name == "allowDiskUse":
                req.setdefault("options", {})["allowDiskUse"] = True if c0 is None else bool(c0)
            if name == "collation":
                req["collation"] = c0
        else:
            raise MongoParseError(f".{name}() is not supported after {method}()")
    p.end()
    return req


def has_write_stage(pipeline) -> bool:
    return any(isinstance(st, dict) and ("$out" in st or "$merge" in st) for st in (pipeline or []))
