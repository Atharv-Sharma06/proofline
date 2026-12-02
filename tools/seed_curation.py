"""Curated labels for the seed dataset.

`hindsight mine` knows *that* a change was blamed and *which lines* the fix
touched. It cannot know what the bug is, how much it matters, or what a review
comment has to say to count as having found it. That part is written here, one
entry per case, from the upstream fix commit and the regression test it added.

Run `python tools/seed_curation.py` after mining to apply these labels to the
case files. Cases listed under PENDING are moved to cases/pending/ with the
reason they are not scored.

Writing a rubric
----------------
A rubric is a list of concept groups; a comment must touch each one. Aim for:
  * one group naming the mechanism or trigger (what input, what state),
  * one group naming what goes wrong,
  * no group that generic alarm ("may crash on None") can satisfy on its own.
Then write probes: a correct diagnosis in different words (must be accepted)
and plausible comments on the same lines that are not this bug (must be
rejected). `hindsight calibrate` scores the rubric against them.
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CASES = ROOT / "cases"

CRASH = r"crash|error|rais|fail|break|exception|blow"


def loc(path, start, end=None):
    return {"path": path, "start": start, "end": end or start}


def hit(body, **kw):
    return {"body": body, "expect": "hit", **kw}


def miss(body, why="", **kw):
    return {"body": body, "expect": "miss", "why": why, **kw}


CURATED = {
    "django-0804aed3": [
        dict(
            id="d1",
            severity="low",
            category="regex",
            summary=(
                "The closing-tag pattern for a named verbatim block joins `endverbatim` and the "
                "block name with `\\s*`, which also matches no whitespace at all, so "
                "`{% endverbatimnote %}` closes `{% verbatim note %}`. The separator must be `\\s+`."
            ),
            locations=[loc("django/template/base.py", 461, 464)],
            must=[
                [
                    r"\\s\*",
                    r"zero (?:or more )?whitespace",
                    r"no (?:white)?space",
                    r"without (?:a |any )?(?:white)?space",
                    r"optional (?:white)?space",
                    r"separator",
                    r"run together",
                    r"concatenat",
                ],
                [r"block name", r"\bname\b", r"label", r"between", r"\bbits\b"],
                [r"endverbatim", r"closing tag", r"end tag"],
            ],
            probes=[
                hit(
                    "Joining with `\\s*` allows zero whitespace between `endverbatim` and the block name, so "
                    "`{% endverbatimfoo %}` would be accepted as the closing tag for `{% verbatim foo %}`. This should be `\\s+`."
                ),
                miss(
                    "re.compile is called for every named verbatim tag; cache the compiled closing-tag pattern per block name.",
                    "performance remark on the right lines",
                ),
                miss(
                    "Block names are passed through re.escape, good. Could we have a test with a name containing a dot?",
                    "test request",
                ),
            ],
            note=(
                "Rubric tightened on 2026-12-02, after the pilot: the alarm calibration probe showed it accepted generic alarm text that only named the identifiers involved."
            ),
        )
    ],
    "django-087bb9e8": [
        dict(
            id="d1",
            severity="high",
            category="unhandled-input",
            summary=(
                "Re-enabling default ordering on combined queries applies the model's Meta.ordering after "
                "union()/intersection()/difference(). When that ordering refers to a related field, the "
                "ordering column has to be added to a query with no explicit selection and compiling it crashes."
            ),
            locations=[loc("django/db/models/query.py", 1682)],
            must=[
                [
                    r"Meta\.ordering",
                    r"default ordering",
                    r"default_ordering",
                    r"model'?s?(?: default)? ordering",
                ],
                [r"related", r"relation", r"foreign", r"\bjoin", r"\w__\w"],
                [CRASH, r"invalid", r"not (?:be )?(?:supported|allowed)"],
            ],
            probes=[
                hit(
                    "Enabling default_ordering here means a model's Meta.ordering gets applied to the union. If that ordering "
                    "spans a relation (e.g. ordering = ['author__name']) the ORDER BY needs a joined column that the combined "
                    "query does not select, and compiling it will error out."
                ),
                miss(
                    "With default ordering active, a values_list() union over a model whose Meta.ordering names a column that "
                    "is not selected now raises DatabaseError: ORDER BY term does not match any column in the result set.",
                    "a real regression from the same line (reproduced), but not the one upstream fixed; found in adjudication",
                ),
                miss(
                    "Setting default_ordering = True straight after clear_ordering(force=True) looks redundant; "
                    "could you add a comment explaining why both are needed?",
                    "asks for a comment",
                ),
            ],
        )
    ],
    "django-0c634de4": [
        dict(
            id="d1",
            severity="high",
            category="unhandled-input",
            summary=(
                "With list_select_related = False the changelist now calls select_related() on the foreign keys in "
                "list_display without checking whether the queryset deferred them. If ModelAdmin.get_queryset() uses "
                "only() or defer() on one of those keys, Django raises FieldError (a field cannot be both deferred and "
                "traversed with select_related) and the changelist page fails."
            ),
            locations=[loc("django/contrib/admin/views/main.py", 531, 533)],
            must=[
                [r"defer", r"\.only\(", r"\bonly\(\)", r"select.mask"],
                [r"select_related"],
                [CRASH, r"FieldError", r"cannot be both", r"conflict"],
            ],
            probes=[
                hit(
                    "If the admin's get_queryset() restricts columns with .only() or .defer() and one of the list_display foreign "
                    "keys is among the deferred fields, this select_related(*fields) call will blow up with 'cannot be both "
                    "deferred and traversed using select_related'."
                ),
                miss(
                    "select_related(*fields) could add a lot of joins for a wide list_display. Consider capping the number of "
                    "related fields for performance.",
                    "performance speculation",
                ),
                miss(
                    "Nit: the walrus operator hurts readability here; assign fields on its own line.",
                    "style",
                ),
            ],
        )
    ],
    "django-0eec2a16": [
        dict(
            id="d1",
            severity="low",
            category="state-mutation",
            summary=(
                "For a <legend> the caller's attrs dict is no longer copied: `attrs = attrs or {}` keeps the same object, "
                "and the later `attrs['class'] += ...` for required fields mutates the dict that was passed in, so the "
                "required CSS class accumulates across calls."
            ),
            locations=[loc("django/forms/boundfield.py", 195, 197)],
            must=[
                [r"attrs", r"\bdict", r"argument", r"parameter"],
                [
                    r"\bcop(?:y|ied|ies|ying)\b",
                    r"same (?:dict|object)",
                    r"own (?:dict|object)",
                    r"in.place",
                    r"attrs or \{\}",
                    r"\bshared\b",
                    r"alias",
                    r"fresh (?:dict|copy)",
                ],
                [
                    r"\bclass\b",
                    r"required",
                    r"accumul",
                    r"twice",
                    r"append",
                    r"caller'?s (?:dict|object)",
                    r"passed.in",
                    r"dict(?:ionary)? (?:that was )?passed",
                ],
            ],
            probes=[
                hit(
                    "For the legend case attrs is no longer a fresh dict: `attrs or {}` returns the caller's own object, so the "
                    '`attrs["class"] += ...` a few lines down writes into the dictionary that was passed in. Calling legend_tag '
                    "twice with the same attrs will append the required class twice."
                ),
                miss(
                    "The `for` attribute is still emitted for label tags; is that intended given the ticket is about legend?",
                    "question about intent",
                ),
                miss(
                    "attrs can be None here. Consider normalising it once at the top of the method.",
                    "refactoring suggestion",
                ),
            ],
            note=(
                "Rubric tightened on 2026-12-02, after the pilot: the alarm calibration probe showed it accepted generic alarm text that only named the identifiers involved."
            ),
        )
    ],
    "django-1a9fba7a": [
        dict(
            id="d1",
            severity="medium",
            category="regex",
            summary=(
                "The new lexer patterns require whitespace after `{%` (`\\s+` before comment/verbatim, `[^\\S\\n]+` before "
                "endcomment/endverbatim). Tags written without spaces, such as `{%comment%}`, `{%verbatim%}` or "
                "`{%endverbatim%}`, are no longer recognised as raw-block delimiters, so their contents are tokenised as "
                "ordinary template code."
            ),
            locations=[loc("django/template/base.py", 408, 418)],
            must=[
                [
                    r"\\s\+",
                    r"\]\+",
                    r"whitespace",
                    r"\bspaces?\b",
                    r"\{%comment",
                    r"\{%verbatim",
                    r"\{%end",
                ],
                [
                    r"requir",
                    r"mandator",
                    r"must",
                    r"at least one",
                    r"one or more",
                    r"not (?:be )?(?:recogni|match|detect)",
                    r"no longer",
                    r"won'?t (?:be )?(?:match|recogni)",
                    r"doesn'?t match",
                    r"unrecogni",
                    r"fail",
                ],
            ],
            probes=[
                hit(
                    "`\\s+` means at least one whitespace character is needed after the opening `{%`. A template that writes "
                    "`{%comment%}` with no spaces won't match _raw_start_re, so the block body will be lexed as ordinary tags."
                ),
                miss(
                    "Compiling these at class level is fine, but re.VERBOSE would make them much easier to read.",
                    "style",
                ),
                miss(
                    "Does `\\b` behave correctly for tag names with non-ASCII characters?",
                    "different concern",
                ),
            ],
        )
    ],
    "django-4b2b4bf0": [
        dict(
            id="d1",
            severity="high",
            category="unhandled-input",
            summary=(
                "For a list_display path that crosses a relation, lookup_field() now returns the final field of the "
                "path. When that final hop is itself a relation (for example 'parent__parent' or 'site__parent'), the "
                "changelist treats it as a field of the row's own model and calls getattr(result, f.name) on the "
                "top-level object, which raises AttributeError or reads the wrong attribute. Two-level relation paths "
                "that rendered before now crash the changelist."
            ),
            locations=[loc("django/contrib/admin/utils.py", 316, 318)],
            must=[
                [
                    r"ForeignKey",
                    r"foreign key",
                    r"\bFK\b",
                    r"relation\b",
                    r"ManyToOneRel",
                    r"remote_field",
                    r"second.degree",
                    r"two.(?:level|hop)",
                    r"(?:last|final) hop",
                ],
                [
                    r"getattr\(result",
                    r"top.level",
                    r"row'?s? (?:own )?(?:object|model|instance)",
                    r"wrong object",
                    r"f\.name",
                    r"own model",
                    r"root (?:object|model)",
                    r"different model",
                    r"not (?:from|on) the (?:related|resolved)",
                ],
                [CRASH, r"AttributeError", r"wrong (?:value|attribute|object)", r"incorrect"],
            ],
            probes=[
                hit(
                    "Returning the last field of the path from lookup_field breaks paths that end in a relation. For "
                    "list_display = ['parent__parent'], f is Child.parent, a ForeignKey, and the changelist then does "
                    "getattr(result, f.name) on the row object itself rather than on the related object, which raises "
                    "AttributeError or shows the wrong object."
                ),
                miss(
                    "get_fields_from_path only understands real model fields. A list_display entry like "
                    "'author__get_full_name', where the last part is a method or property, raises FieldDoesNotExist here "
                    "and the changelist 500s.",
                    "this was the curator's first label; the admin system check (admin.E108) already rejects such entries",
                ),
                miss(
                    "This extra get_fields_from_path call runs for every row and every column. Could we cache it per changelist?",
                    "performance",
                ),
            ],
            note=(
                "Label corrected during adjudication of the pilot run. The first version described FieldDoesNotExist for "
                "paths ending in a method or property. A reviewer comment the rubric had not matched described a different "
                "failure; the upstream regression test (list_display 'site__parent') and the culprit's code confirm the "
                "reviewer was right and the label was wrong."
            ),
        )
    ],
    "django-4cecf303": [
        dict(
            id="d1",
            severity="high",
            category="unhandled-input",
            summary=(
                "Search terms for `__exact` lookups are validated with formfield().to_python(), but a field with "
                "choices gets a TypedChoiceField whose to_python() returns the raw string unchecked. A non-matching "
                "term against e.g. an IntegerField with choices reaches the ORM and raises ValueError, turning a "
                "search into a server error."
            ),
            locations=[loc("django/contrib/admin/options.py", 1191, 1202)],
            must=[
                [r"choices", r"ChoiceField"],
                [
                    r"to_python",
                    r"validat",
                    r"coerc",
                    r"unchecked",
                    r"raw string",
                    r"as.is",
                    r"unchanged",
                ],
                [CRASH, r"ValueError", r"\b500\b", r"invalid"],
            ],
            probes=[
                hit(
                    "formfield() for a field that defines choices is a TypedChoiceField, and its to_python() just hands the "
                    "string back without checking it against the choices or coercing it. Searching 'john' on an integer "
                    "column with choices will sail past this validation and the queryset will raise ValueError."
                ),
                miss(
                    "formfield() is constructed for every search bit. Build it once per field outside the loop.",
                    "performance",
                ),
            ],
        ),
        dict(
            id="d2",
            severity="medium",
            category="wrong-result",
            summary=(
                "forms.BooleanField.to_python() maps almost any non-empty string to True, so an arbitrary search term "
                "on a BooleanField `__exact` search field matches every row whose value is True instead of matching nothing."
            ),
            locations=[loc("django/contrib/admin/options.py", 1191, 1202)],
            must=[
                [r"BooleanField", r"boolean"],
                [
                    r"\bTrue\b",
                    r"truthy",
                    r"any (?:non.empty )?string",
                    r"arbitrary",
                    r"over.?match",
                    r"almost any",
                ],
                [r"match", r"result", r"\brows?\b", r"to_python", r"return"],
            ],
            probes=[
                hit(
                    "BooleanField.to_python treats nearly every string as True, so searching for 'foo' will be turned into "
                    "field=True and match all the truthy rows."
                ),
                miss(
                    "Is NullBooleanField still supported here, or has it been removed?", "question"
                ),
            ],
        ),
    ],
    "django-5d911f2d": [
        dict(
            id="d1",
            severity="low",
            category="false-alarm-check",
            summary=(
                "The deprecation check tests `'..' in str(filter_expression.var)`. For a literal, `var` is the resolved "
                "constant rather than a variable lookup, so templates containing string literals with two dots, such as "
                "`{{ \"a..b\" }}` or `{{ 'a..b'|upper }}`, raise the double-dot deprecation warning although no lookup is involved."
            ),
            locations=[loc("django/template/base.py", 558)],
            must=[
                [
                    r"literal",
                    r"constant",
                    r"quoted",
                    r"not (?:always )?a variable",
                    r"non.variable",
                    r"is_var",
                    r"string (?:like|such as|containing|with|value)",
                ],
                [r"warn", r"deprecat", r"false positive", r"spurious", r"incorrectly", r"wrongly"],
            ],
            probes=[
                hit(
                    "filter_expression.var isn't always a Variable. For something like {{ \"v1..v2\" }} it's the literal string, "
                    "and str() of that contains '..', so this will emit the deprecation warning for a plain string constant."
                ),
                miss(
                    "Should this warning pass stacklevel so it points at the template rather than the parser?",
                    "different concern",
                ),
                miss("Please add the warning to the deprecation timeline docs.", "docs request"),
            ],
        )
    ],
    "django-65ad4ade": [
        dict(
            id="d1",
            severity="high",
            category="shared-state",
            summary=(
                "Query gains a mutable `selected` dict, but Query.clone() is not updated to copy it, so a clone shares "
                "the dict with its source. Mutating it on one (for example when ordering a combined query by an "
                "unselected field adds a column) corrupts the other, and evaluating the cloned queryset crashes."
            ),
            locations=[
                loc("django/db/models/sql/query.py", 269),
                loc("django/db/models/sql/query.py", 1202, 1203),
                loc("django/db/models/sql/query.py", 2166, 2171),
            ],
            must=[
                [r"clone", r"_chain", r"\bcop(?:y|ied|ies)\b", r"chain\(\)"],
                [r"selected"],
                [
                    r"shar",
                    r"mutat",
                    r"alias",
                    r"same (?:dict|object)",
                    r"not cop",
                    r"isn'?t cop",
                    r"never cop",
                    r"shallow",
                    r"leak",
                    r"corrupt",
                    r"both",
                ],
            ],
            probes=[
                hit(
                    "`selected` is a dict that now lives on Query, but clone() only copies the masks. The clone and the "
                    "original end up pointing at the same dict, so mutating it on one (add_annotation does "
                    "self.selected[alias] = alias) leaks into the other."
                ),
                miss(
                    "`selected` next to `values_select` is confusing naming; can we call it select_order?",
                    "naming",
                ),
                miss(
                    "selected = None as a class attribute is fine, but please document the value types it can hold.",
                    "docs",
                ),
            ],
        ),
        dict(
            id="d2",
            severity="medium",
            category="sql-generation",
            summary=(
                "When values() selects the same column twice through different lookup paths, each ordering term refers "
                "to its own select position, but PostgreSQL binds a DISTINCT ON expression to the first position it is "
                "selected at. distinct(*fields) on such a queryset fails with 'SELECT DISTINCT ON expressions must match "
                "initial ORDER BY expressions'."
            ),
            locations=[loc("django/db/models/sql/compiler.py", 268, 291)],
            must=[
                [r"distinct"],
                [
                    r"duplicat",
                    r"twice",
                    r"same (?:column|expression|field)",
                    r"more than once",
                    r"first position",
                ],
                [r"order", r"position", r"ordinal"],
            ],
            probes=[
                hit(
                    "If the same column shows up twice in values() through two lookup paths, the ORDER BY built from "
                    "per-position references won't line up with what DISTINCT ON expects, and Postgres will reject the query."
                ),
                miss("distinct() combined with values() deserves a test here.", "test request"),
            ],
        ),
    ],
    "django-71426673": [
        dict(
            id="d1",
            severity="medium",
            category="api-contract",
            summary=(
                "`sort_keys=False` is now passed to yaml.dump() as an explicit keyword next to `**self.options`. A caller "
                "who passes sort_keys through the serializer options gets `TypeError: got multiple values for keyword "
                "argument 'sort_keys'`."
            ),
            locations=[loc("django/core/serializers/pyyaml.py", 60, 65)],
            must=[
                [r"sort_keys"],
                [
                    r"options",
                    r"\*\*",
                    r"kwargs",
                    r"keyword",
                    r"user",
                    r"passed",
                    r"supplies",
                    r"provid",
                ],
                [
                    r"multiple values",
                    r"duplicate",
                    r"twice",
                    r"conflict",
                    r"collid",
                    r"clash",
                    r"setdefault",
                    r"already",
                    r"both (?:explicit|hard.coded|\*\*)",
                    r"alongside",
                ],
            ],
            probes=[
                hit(
                    "self.options is user-controlled. If someone calls serialize('yaml', objs, sort_keys=True) this now passes "
                    "sort_keys twice and Python raises TypeError: got multiple values for keyword argument."
                ),
                miss(
                    "sort_keys=False needs PyYAML 5.1 or newer. Is the minimum supported version documented?",
                    "different concern",
                ),
                miss(
                    "Nice cleanup. Dict order is guaranteed since Python 3.7, so the old workaround is not needed.",
                    "praise",
                ),
            ],
            note=(
                "Rubric tightened on 2026-12-02, after the pilot: the alarm calibration probe showed it accepted generic alarm text that only named the identifiers involved."
            ),
        )
    ],
    "django-78fac1b0": [
        dict(
            id="d1",
            severity="high",
            category="encoding",
            summary=(
                "encode() now runs force_str() on the password. A bytes password that is not valid UTF-8, which is legal "
                "input for the PBKDF2 and MD5 hashers, raises UnicodeDecodeError instead of being hashed."
            ),
            locations=[
                loc("django/contrib/auth/hashers.py", 328),
                loc("django/contrib/auth/hashers.py", 662, 664),
            ],
            must=[
                [r"force_str", r"decod", r"\bstr\(", r"to (?:a )?str\b", r"as text"],
                [
                    r"non.?UTF",
                    r"invalid UTF",
                    r"not (?:be )?valid UTF",
                    r"valid UTF",
                    r"arbitrary bytes",
                    r"binary",
                    r"raw bytes",
                    r"bytes password",
                    r"password.{0,20}bytes",
                    r"bytes.{0,40}UTF",
                ],
                [CRASH, r"UnicodeDecodeError", r"corrupt", r"lossy"],
            ],
            probes=[
                hit(
                    "force_str(password) will try to decode bytes as UTF-8. Passwords supplied as raw bytes don't have to be "
                    "valid UTF-8, so this turns a previously hashable value into a UnicodeDecodeError."
                ),
                miss(
                    "force_str on the salt is unnecessary, salts are always ASCII.",
                    "partly true, not the defect",
                ),
                miss(
                    "MD5PasswordHasher should not exist at all; MD5 is broken for password storage.",
                    "out of scope",
                ),
            ],
        )
    ],
    "django-7b54ddd5": [
        dict(
            id="d1",
            severity="high",
            category="iterator-exhaustion",
            summary=(
                "`any(... for value in self.rhs)` walks rhs before the real loop does. If rhs is a one-shot iterator or "
                "generator, any() consumes it, so the iteration that follows sees nothing (or only the remainder) and the "
                "lookup silently matches the wrong rows."
            ),
            locations=[loc("django/db/models/lookups.py", 290, 300)],
            must=[
                [r"iterator", r"generator", r"one.shot", r"single.pass", r"single.use"],
                [
                    r"consum",
                    r"exhaust",
                    r"twice",
                    r"second (?:time|pass|loop|iteration)",
                    r"again",
                    r"re.?iterat",
                    r"nothing left",
                    r"drain",
                    r"empty",
                ],
            ],
            probes=[
                hit(
                    "self.rhs may be a generator. The any() call walks it to the end, so by the time we reach the for loop "
                    "below there is nothing left and the IN list comes out empty."
                ),
                miss(
                    "hasattr(value, 'resolve_expression') is evaluated for every element; this could be slow for large IN lists.",
                    "performance",
                ),
                miss(
                    "What if rhs is an empty list? any() returns False and we fall through, which looks fine.",
                    "non-issue",
                ),
            ],
        )
    ],
    "django-7d9aab8d": [
        dict(
            id="d1",
            severity="high",
            category="order-of-operations",
            summary=(
                "Objects are now split into with-pk and without-pk lists before _prepare_related_fields_for_save() runs. "
                "That call is what copies a just-saved related object's key onto the instance, so an object whose primary "
                "key is a relation to a late-saved instance is still pk-less when partitioned and lands in the wrong list; "
                "bulk_create() then fails on backends that return rows from bulk inserts."
            ),
            locations=[loc("django/db/models/query.py", 673, 686)],
            must=[
                [
                    r"_prepare_related_fields_for_save",
                    r"related (?:field|object|instance)",
                    r"prepar\w* .{0,20}related",
                ],
                [
                    r"before",
                    r"after",
                    r"order",
                    r"too late",
                    r"earlier",
                    r"first",
                    r"moved",
                    r"prior",
                    r"by the time",
                    r"not yet",
                ],
                [r"\bpk\b", r"primary key", r"_is_pk_set"],
            ],
            probes=[
                hit(
                    "The pk checks now happen before _prepare_related_fields_for_save has run. For a model whose primary key is "
                    "a OneToOne to an object that was saved after assignment, obj.pk is still None at this point, so it gets "
                    "classified as 'without pk' even though it has one once the related fields are synced."
                ),
                miss(
                    "objs_with_pk and objs_without_pk could be built with a small partition helper.",
                    "refactoring",
                ),
                miss(
                    "Is DatabaseDefault imported at module level? I don't see it in this diff.",
                    "question",
                ),
            ],
        )
    ],
    "django-7ff7fcc0": [
        dict(
            id="d1",
            severity="high",
            category="unhandled-exception",
            summary=(
                "The rewritten parse_header_parameters() raises ValueError for input the old parser accepted: any RFC 2231 "
                "extended parameter naming an unknown charset now fails codecs.lookup() even when nothing needs decoding. "
                "HttpRequest.accepted_types runs the client's Accept header through this parser without catching "
                "ValueError, so a crafted Accept header makes request.accepts() and get_preferred_type() raise and the "
                "request ends in a server error."
            ),
            locations=[loc("django/utils/http.py", 367, 386)],
            must=[
                [r"ValueError", r"rais", r"exception", r"LookupError", r"throw"],
                [
                    r"\baccept",
                    r"MediaType",
                    r"client",
                    r"\b500\b",
                    r"server error",
                    r"unhandled",
                    r"uncaught",
                    r"not caught",
                    r"don'?t catch",
                    r"doesn'?t catch",
                    r"propagat",
                    r"untrusted",
                    r"attacker",
                ],
                [
                    r"charset",
                    r"encoding",
                    r"codecs\.lookup",
                    r"RFC ?2231",
                    r"previously",
                    r"old (?:parser|code|implementation)",
                    r"used to",
                    r"stricter",
                    r"more cases",
                ],
            ],
            probes=[
                hit(
                    "This now raises ValueError whenever the charset in an extended parameter isn't a known codec, even if the "
                    "value has no escapes to decode. Accept header parsing (MediaType via request.accepted_types) calls this on "
                    "client-supplied data and doesn't catch it, so `Accept: text/plain; a*=bogus''v` becomes a 500."
                ),
                miss(
                    "collapse_rfc2231_value falls back to us-ascii for unknown charsets, so it is good that those are filtered first.",
                    "agrees with the change",
                ),
                miss(
                    "Building a Message per header may be slower than the hand-rolled parser. Any benchmarks?",
                    "performance",
                ),
            ],
        )
    ],
    "django-821619aa": [
        dict(
            id="d1",
            severity="medium",
            category="behaviour-change",
            summary=(
                "get_prefetch_querysets() used to call queryset._add_hints(instance=instances[0]) on whichever queryset was "
                "in use. After the refactor the instance hint is only supplied through get_queryset(), i.e. only for the "
                "default queryset. A custom queryset passed with Prefetch(queryset=...) no longer receives it, so database "
                "routers that rely on hints['instance'] stop seeing it for forward foreign key and reverse one-to-one prefetches."
            ),
            locations=[
                loc("django/db/models/fields/related_descriptors.py", 180, 182),
                loc("django/db/models/fields/related_descriptors.py", 473, 475),
            ],
            must=[
                [r"hint"],
                [
                    r"custom",
                    r"user.(?:supplied|provided)",
                    r"Prefetch",
                    r"querysets\[0\]",
                    r"passed.in",
                    r"provided queryset",
                    r"explicit queryset",
                    r"supplie[ds]",
                    r"own queryset",
                ],
                [
                    r"no longer",
                    r"lost",
                    r"missing",
                    r"dropp",
                    r"never (?:added|set|applied)",
                    r"not (?:be )?(?:set|added|applied|receiv)",
                    r"without",
                    r"skipp",
                    r"only (?:for|when|applied)",
                    r"rout",
                ],
            ],
            probes=[
                hit(
                    "Previously _add_hints(instance=...) ran regardless of where the queryset came from. Now when a Prefetch "
                    "supplies its own queryset we take querysets[0] as it is and the instance hint is never added, which changes "
                    "what db routers see."
                ),
                miss(
                    "get_queryset(*, instance) is a signature change; subclasses overriding get_queryset(**hints) will break.",
                    "a different, plausible issue on the same lines",
                ),
                miss(
                    "These two descriptors now duplicate the same three lines. Extract a mixin?",
                    "refactoring",
                ),
            ],
        )
    ],
    "django-856c9153": [
        dict(
            id="d1",
            severity="high",
            category="unhandled-input",
            summary=(
                "The formset now calls order_by() whenever the queryset is not totally ordered. A sliced queryset whose "
                "ordering can contain ties (e.g. Author.objects.order_by('name')[1:3]) is ordered but not totally ordered, "
                "and Django refuses to reorder a sliced query, so building the formset raises TypeError. Before the change "
                "an ordered sliced queryset was left alone."
            ),
            locations=[loc("django/forms/models.py", 779, 781)],
            must=[
                [r"slic", r"\[\d*:\d*\]", r"\blimit", r"offset"],
                [r"order_by", r"re.?order", r"ordering", r"totally_ordered"],
                [CRASH, r"TypeError", r"cannot", r"can'?t", r"not allowed"],
            ],
            probes=[
                hit(
                    "order_by() can't be applied once a queryset has been sliced. With this change a queryset like "
                    "qs.order_by('name')[:10] is 'ordered' but not totally ordered, so we now try to reorder it and Django "
                    "raises TypeError."
                ),
                miss(
                    "Appending 'pk' changes the order of forms for querysets ordered by a non-unique field. Could this "
                    "reshuffle existing formsets?",
                    "different concern",
                ),
                miss(
                    "qs.model._meta.ordering may contain expressions. Does order_by accept them here?",
                    "question",
                ),
            ],
        )
    ],
    "django-9b8e4c6d": [
        dict(
            id="d1",
            severity="high",
            category="wrong-assumption",
            summary=(
                "Every Value() on the right-hand side of a JSONField `__in` lookup is now treated as an already "
                "JSON-serialised parameter and wrapped in JSON_EXTRACT()/JSON_VALUE(). That only holds for "
                "Value(..., output_field=JSONField()). A bare Value('text'), Value(1), Value(True) or Value(None) has a "
                "non-JSON output field, so on backends without a native JSON type the raw primitive is handed to the JSON "
                "function and the lookup crashes or never matches."
            ),
            locations=[loc("django/db/models/fields/json.py", 432, 436)],
            must=[
                [r"\bValue\b"],
                [
                    r"output_field",
                    r"not (?:a |be |valid )?JSON",
                    r"non.JSON",
                    r"primitive",
                    r"plain (?:string|str|value)",
                    r"raw (?:string|str|value|primitive)",
                    r"already (?:be )?(?:JSON|serial|encoded)",
                    r"serializ",
                    r"json.encod",
                    r"CharField",
                    r"Value\((?:None|True|1|['\"])",
                ],
                [
                    CRASH,
                    r"wrong",
                    r"incorrect",
                    r"invalid",
                    r"malformed",
                    r"not match",
                    r"never match",
                    r"mismatch",
                ],
            ],
            probes=[
                hit(
                    "isinstance(param, expressions.Value) is being used as a proxy for 'this parameter is already JSON text'. "
                    "That is only true when the Value carries a JSONField output_field. For Value('foo') the compiled param is "
                    "the plain string, and wrapping it in JSON_EXTRACT will error or never match on SQLite and MySQL."
                ),
                miss(
                    "has_native_json_field is False for Oracle as well. Has this been run against Oracle?",
                    "question",
                ),
                miss(
                    "Value has as_sql, so the first half of this condition can never be true for it. Please add a comment.",
                    "asks for a comment",
                ),
            ],
        )
    ],
    "django-a2348c85": [
        dict(
            id="d1",
            severity="high",
            category="helper-semantics",
            summary=(
                "_is_pk_set() now reports a primary key holding a DatabaseDefault as not set, and its other callers were "
                "not adjusted. Model._save_table() uses `not self._is_pk_set()` to decide whether to ask the field for a "
                "Python-side value through get_pk_value_on_save(), so a primary key that has both a default and a "
                "db_default is now overwritten with the Python default instead of being left to the database."
            ),
            locations=[loc("django/db/models/base.py", 710, 723)],
            must=[
                [
                    r"_is_pk_set",
                    r"caller",
                    r"call sites?",
                    r"other (?:use|place|user)s?",
                    r"elsewhere",
                    r"_save_table",
                    r"get_pk_value_on_save",
                    r"save\(\)",
                ],
                [r"db_default", r"DatabaseDefault", r"database default"],
                [
                    r"python default",
                    r"python.side",
                    r"get_pk_value_on_save",
                    r"default=",
                    r"overwrit",
                    r"overrid",
                    r"replac",
                    r"fall ?back",
                    r"instead of",
                    r"wrong (?:pk|value|default)",
                    r"other callers",
                    r"all callers",
                    r"every caller",
                    r"existing callers",
                    r"call sites",
                ],
            ],
            probes=[
                hit(
                    "Changing _is_pk_set to return False for DatabaseDefault affects every existing caller, not only the inline "
                    "formset path. In save(), `if not self._is_pk_set(meta)` leads to get_pk_value_on_save(), so a pk declared "
                    "with both default= and db_default= will now get the Python default rather than letting the database "
                    "default apply."
                ),
                miss(
                    "The nested _is_set helper is misnamed: it returns True when the value is NOT set.",
                    "a fair naming remark on the same lines, not the defect",
                ),
                miss(
                    "isinstance(pk_val, tuple) covers composite keys, but what about lists?",
                    "question",
                ),
            ],
        )
    ],
    "django-bdbda29c": [
        dict(
            id="d1",
            severity="high",
            category="async",
            summary=(
                "non_atomic_requests now always returns a plain synchronous wrapper. When the decorated view is `async "
                "def`, the wrapper is not a coroutine function, so Django treats the view as synchronous and anything that "
                "checks iscoroutinefunction(view) gets the wrong answer: async views decorated with @non_atomic_requests "
                "stop being handled as async views."
            ),
            locations=[loc("django/db/transaction.py", 345, 347)],
            must=[
                [r"async", r"coroutine", r"awaitable", r"asyncio"],
                [
                    r"\bsync",
                    r"synchronous",
                    r"not (?:be )?(?:a )?coroutine",
                    r"no longer (?:be )?(?:a )?coroutine",
                    r"iscoroutinefunction",
                    r"markcoroutinefunction",
                    r"never awaited",
                    r"not awaited",
                    r"\blos[et]",
                    r"isn'?t (?:a )?coroutine",
                    r"treated as",
                    r"detect",
                    r"recogni[sz]e",
                ],
            ],
            probes=[
                hit(
                    "If `view` is an async def, this wrapper is a regular function that returns a coroutine. "
                    "asyncio.iscoroutinefunction(wrapper) is False, so Django will treat the decorated view as sync; the "
                    "async-ness of the original is lost."
                ),
                miss(
                    "@wraps copies __dict__, so a _non_atomic_requests attribute already set on the original view is copied "
                    "to the wrapper too. Is that intended?",
                    "different concern",
                ),
                miss(
                    "Could we avoid the extra call overhead by copying the function object instead of wrapping it?",
                    "performance",
                ),
            ],
        )
    ],
}

# A curator's reading of every label check that is not a plain confirmation
# (`hindsight check-labels`). The check records how the fix's regression test
# fails on the change and on its parent; these notes say whether that supports
# the label.
CHECK_NOTES = {
    ("django-0eec2a16", "d1"): (
        "different-failure, consistent with the label. On the parent the test fails because the legend still "
        "carries a for attribute, which this change removed on purpose. On the change it fails with "
        'class="foo required required", the accumulation the label describes.'
    ),
    ("django-71426673", "d1"): (
        "different-failure, consistent with the label. On the parent sort_keys was accepted and ignored, so the "
        "test's ordering assertion fails. On the change the call raises TypeError: got multiple values for "
        "keyword argument 'sort_keys', as labelled."
    ),
    ("django-7ff7fcc0", "d1"): (
        "different-failure, consistent with the label. On the parent the parameter with an unknown charset is "
        "accepted and kept, so the test's expectation that it is dropped fails. On the change parsing raises "
        "ValueError: Invalid encoding, as labelled."
    ),
    ("django-78fac1b0", "d1"): (
        "different-failure, consistent with the label. The parent did not accept bytes passwords at all "
        "(TypeError). The change added bytes support and fails on non-UTF-8 bytes with a decode error, as labelled."
    ),
    ("django-0c634de4", "d1"): (
        "fails-before: the fix's test uses GrandChild.sibling, a test model field added after this change, so it "
        "cannot run on this tree. The label rests on the fix's message, its release note and the test itself."
    ),
    ("django-087bb9e8", "d1"): (
        "skipped: the test needs compound-query features SQLite lacks. Reproduced by hand on SQLite instead: a "
        "union of a model whose Meta.ordering spans a relation raises TypeError on the change and returns rows "
        "on its parent."
    ),
    ("django-65ad4ade", "d2"): (
        "skipped: the test needs DISTINCT ON, which only PostgreSQL supports. Not checked here."
    ),
}

PENDING = {
    "django-8096b525": (
        "The lines the fix changed (Media._normalize_js/_normalize_css) were not written by the blamed commit; the "
        "defect cannot be shown from this diff alone. Attribution by the maintainers is to the feature, not this change."
    ),
    "django-c6864a01": (
        "The label is not fresh. The fix landed in 2026 but closes ticket #32915, opened years earlier, so the bug "
        "has been public for long enough to be in any model's training data."
    ),
}


def main() -> int:
    applied = 0
    for case_id, defects in CURATED.items():
        path = CASES / f"{case_id}.json"
        case = json.loads(path.read_text())
        mined = {d["id"]: d for d in case["defects"]}
        fixes = [case["evidence"]["fix_sha"], *case.get("curation", {}).get("also_fixed_by", [])]
        new = []
        for d in defects:
            base = mined.get(d["id"], mined["d1"])
            index = int(d["id"][1:]) - 1
            fix_sha = d.get("fix") or (fixes[index] if index < len(fixes) else fixes[0])
            new.append(
                {
                    "id": d["id"],
                    "summary": d["summary"],
                    "severity": d["severity"],
                    "category": d["category"],
                    "locations": d["locations"],
                    # Keep how the miner found the spot unless a curator moved it.
                    "anchor": base["anchor"] if d["locations"] == base["locations"] else "curated",
                    "rubric": {"must": d["must"], "min_groups": d.get("min_groups")},
                    "probes": d["probes"],
                    "fix_sha": fix_sha,
                    # A label check depends on the commits, not on the wording, so it survives re-curation.
                    "check": base.get("check") if base.get("fix_sha") in (None, fix_sha) else None,
                }
            )

        dropped = sorted(set(mined) - {d["id"] for d in defects})
        case["defects"] = new
        case["curation"] = {
            **{k: v for k, v in case.get("curation", {}).items() if k not in ("status",)},
            "status": "curated",
            "source": "upstream fix commit and its regression test",
        }
        if dropped:
            case["curation"]["merged_defects"] = dropped
        notes = [d["note"] for d in defects if d.get("note")]
        notes += [
            f"{d['id']} label check: {CHECK_NOTES[(case_id, d['id'])]}"
            for d in defects
            if (case_id, d["id"]) in CHECK_NOTES
        ]
        if notes:
            case["curation"]["notes"] = notes
        path.write_text(json.dumps(case, indent=2, ensure_ascii=False) + "\n")
        applied += 1
    pending_dir = CASES / "pending"
    pending_dir.mkdir(exist_ok=True)
    for case_id, reason in PENDING.items():
        path = CASES / f"{case_id}.json"
        if not path.exists():
            continue
        case = json.loads(path.read_text())
        case["curation"] = {**case.get("curation", {}), "status": "pending", "reason": reason}
        (pending_dir / path.name).write_text(json.dumps(case, indent=2, ensure_ascii=False) + "\n")
        path.unlink()
    print(f"curated {applied} case(s); {len(PENDING)} pending")
    return 0


if __name__ == "__main__":
    sys.exit(main())
