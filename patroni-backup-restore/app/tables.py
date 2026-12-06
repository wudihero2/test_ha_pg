"""Shared, URL-based column filters. SQL expressions come only from code-defined columns."""
import math
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from urllib.parse import urlencode

from .cluster import parse_ts


@dataclass
class Column:
    key: str
    label: str
    kind: str = "text"
    choices: tuple = ()
    sql: str = ""
    getter: object = None

    def value(self, row):
        return self.getter(row) if self.getter else row.get(self.key)


class Table:
    def __init__(self, columns, args, path, zone, default, direction="asc", keep=None):
        self.columns, self.path, self.zone = columns, path, zone
        self.params = {k: str(v) for k, v in (keep or {}).items() if v is not None and v != ""}
        self.sort = args.get("sort", default)
        if self.sort not in {c.key for c in columns}:
            self.sort = default
        self.direction = args.get("dir", direction)
        if self.direction not in ("asc", "desc"):
            self.direction = direction
        self.params.update(sort=self.sort, dir=self.direction)
        self.filters, self.heads = [], []
        for col in columns:
            name = "f_" + col.key
            names = [name + "_from", name + "_to"] if col.kind in ("date", "number") else [name]
            values = [args.get(n, "").strip()[:200] for n in names]
            parsed = []
            for i, value in enumerate(values):
                if not value:
                    parsed.append(None)
                    continue
                if col.kind == "date":
                    day = date.fromisoformat(value)
                    # Inclusive local calendar dates, including DST transitions.
                    if i == 1:
                        day += timedelta(days=1)
                    parsed.append(datetime.combine(day, time(), zone).timestamp())
                elif col.kind == "number":
                    number = float(value)
                    if not math.isfinite(number):
                        raise ValueError("non-finite filter")
                    parsed.append(number)
                elif col.kind == "select":
                    if value not in dict(col.choices):
                        raise ValueError("unknown choice")
                    parsed.append(value)
                else:
                    parsed.append(value.casefold())
                self.params[names[i]] = value
            if len(parsed) == 2 and all(v is not None for v in parsed):
                if parsed[0] > parsed[1] or (col.kind == "date" and parsed[0] == parsed[1]):
                    raise ValueError("reversed range")
            self.filters.append((col, names, values, parsed))
        for col, names, values, parsed in self.filters:
            on = self.sort == col.key
            self.heads.append(dict(
                label=col.label, kind=col.kind, names=names, values=values, choices=col.choices,
                active=any(values), chip=dict(col.choices).get(values[0], values[0]) if len(values) == 1
                else " ~ ".join(v or "…" for v in values),
                hidden=self.hidden(*names), clear=self.url(remove=names),
                url=self.url(sort=col.key, dir="desc" if on and self.direction == "asc" else "asc"),
                arrow=("▲" if self.direction == "asc" else "▼") if on else "",
                aria=("ascending" if self.direction == "asc" else "descending") if on else "none"))
        self.filtered = any(h["active"] for h in self.heads)
        self.clear = self.url(remove=[n for _, names, _, _ in self.filters for n in names])
        self.total = self.page = self.pages = self.size = 0

    def url(self, remove=(), **changes):
        params = {k: v for k, v in self.params.items() if k not in remove}
        params.update(changes)
        return self.path + "?" + urlencode({k: v for k, v in params.items() if v != "" and v is not None})

    def hidden(self, *exclude):
        return [(k, v) for k, v in self.params.items() if k not in exclude]

    def apply(self, rows):
        def normalized(col, row):
            value = col.value(row)
            if value is None or value == "":
                return None
            if col.kind == "date":
                d = parse_ts(value)
                return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp() if d else None
            if col.kind == "number":
                return float(value)
            return str(value).casefold()

        def matches(row):
            for col, _, _, parsed in self.filters:
                if not any(v is not None for v in parsed):
                    continue
                value = normalized(col, row)
                if value is None:
                    return False
                if col.kind == "text":
                    if parsed[0] not in value:
                        return False
                elif col.kind == "select":
                    if parsed[0].casefold() != value:
                        return False
                elif ((parsed[0] is not None and value < parsed[0]) or
                      (parsed[1] is not None and (value >= parsed[1] if col.kind == "date" else value > parsed[1]))):
                    return False
            return True

        rows = [r for r in rows if matches(r)]
        col = next(c for c in self.columns if c.key == self.sort)
        # Missing values always go last, in either direction.
        present = [r for r in rows if normalized(col, r) is not None]
        missing = [r for r in rows if normalized(col, r) is None]
        self.total = len(rows)
        return sorted(present, key=lambda r: normalized(col, r), reverse=self.direction == "desc") + missing

    def sql(self):
        conditions, args = [], []
        for col, _, _, parsed in self.filters:
            expr = col.sql or col.key
            if col.kind == "date":
                expr = f"julianday({expr})"
            if col.kind == "text" and parsed[0] is not None:
                conditions.append(f"instr(casefold(coalesce({expr}, '')), ?) > 0")
                args.append(parsed[0])
            elif col.kind == "select" and parsed[0] is not None:
                conditions.append(f"{expr} = ?")
                args.append(parsed[0])
            elif col.kind in ("date", "number"):
                for val, op in zip(parsed, (">=", "<" if col.kind == "date" else "<=")):
                    if val is not None:
                        conditions.append(f"{expr} {op} " + ("julianday(?)" if col.kind == "date" else "?"))
                        args.append(datetime.fromtimestamp(val, timezone.utc).isoformat() if col.kind == "date" else val)
        col = next(c for c in self.columns if c.key == self.sort)
        expr = col.sql or col.key
        if col.kind == "date":
            expr = f"julianday({expr})"
        elif col.kind in ("text", "select"):
            expr = f"casefold({expr})"
        order = f"({expr}) IS NULL, {expr} {self.direction.upper()}, id {self.direction.upper()}"
        return conditions, args, order
