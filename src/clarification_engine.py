"""
Clarification Engine
---------------------
Given a natural-language question and the DB schema, decides whether the
question is ambiguous enough that generating SQL directly is risky, and if
so, produces a single, targeted clarifying question.

Ambiguity is detected via the LLM itself (schema-grounded), rather than
hand-written regex rules, so it generalizes to new schemas. We prompt for
strict JSON so the pipeline can parse it reliably.

Ambiguity classes we specifically prompt the model to check for:
  1. Column/attribute exists in multiple tables with different meaning
     (e.g. "amount" -> orders.amount vs payments.amount)
  2. Vague quantifiers without a concrete number ("top", "recent", "a few")
  3. Vague/relative time references with no resolvable anchor
  4. Ambiguous entity reference (a name/term that could map to >1 table
     or column)
  5. Missing filter that materially changes the result (e.g. "cancelled
     orders" -- cancelled per orders.status or per payments.status?)
"""

from dataclasses import dataclass

import config
from src import llm_client, schema_utils

SYSTEM_PROMPT = """You are an ambiguity checker for a text-to-SQL system.
Given a database schema and a user's natural language question, decide if
the question is genuinely ambiguous with respect to THIS schema -- i.e.
there are two or more reasonably different SQL queries that could satisfy
the wording, and picking the wrong one would give a misleading answer.

Do NOT flag a question as ambiguous just because it's simple. Only flag it
when the schema itself creates a real fork in interpretation (e.g. a column
name exists in more than one table with different meaning, a vague
quantifier with no number, an unresolvable relative date, etc).

Respond with STRICT JSON only, no markdown fences, no commentary, in this
exact shape:
{
  "ambiguous": true or false,
  "reason": "short internal explanation of why (or why not)",
  "clarification_question": "a single, concrete question to ask the user to resolve the ambiguity, or empty string if not ambiguous"
}

WORKED EXAMPLES (from an unrelated library database; follow this pattern of
judgment, applied to whatever schema you are given):

Schema: books(title, genre, added_on), members(name, branch),
loans(status, loan_date, due_date), reservations(status, reserved_on)

Question: "How long is the wait for book 7?"
-> ambiguous: false if only one column could measure a wait, true if the
schema offers more than one. Here neither loans nor reservations is named
and both could apply. clarification_question: "Do you mean until the current
loan is due back, or how long the reservation queue is?"

Question: "Who are our most active members?"
-> ambiguous: true. "most active" has no number and no metric (loans?
reservations?). clarification_question: "How many members, and ranked by
what -- loans or reservations?"

Question: "List all members of the Central branch."
-> ambiguous: false. "branch" exists only in members, and "Central" is a
concrete filter value. No fork in interpretation.

Question: "How many loans are 'overdue'?"
-> ambiguous: false. "status" also exists in reservations, but the question
explicitly says loans. Context fully resolves it.

Question: "Which books are new?"
-> ambiguous: true. "new" has no defined cutoff, and different cutoffs
return different books. clarification_question: "How recently must a book
have been added to count as new?"
"""

USER_PROMPT_TEMPLATE = """SCHEMA:
{schema}

KNOWN AMBIGUOUS COLUMN NAMES (appear in multiple tables): {ambiguous_cols}

USER QUESTION:
"{question}"

Return the JSON now."""


@dataclass
class ClarificationResult:
    ambiguous: bool
    reason: str
    question: str


def check_ambiguity(nl_question: str, db_path: str = None) -> ClarificationResult:
    schema_text = schema_utils.get_schema_text(db_path)
    ambiguous_cols = list(schema_utils.find_ambiguous_columns(db_path).keys())

    user_prompt = USER_PROMPT_TEMPLATE.format(
        schema=schema_text,
        ambiguous_cols=ambiguous_cols,
        question=nl_question,
    )
    result = llm_client.chat_json(SYSTEM_PROMPT, user_prompt)

    return ClarificationResult(
        ambiguous=bool(result.get("ambiguous", False)),
        reason=result.get("reason", ""),
        question=result.get("clarification_question", ""),
    )


def resolve_with_answer(nl_question: str, clarification_question: str, user_answer: str) -> str:
    """
    Folds the clarification Q&A back into a single, disambiguated
    natural-language question that the SQL generator can consume directly.
    """
    system_prompt = (
        "You rewrite an ambiguous question into a single, fully specified "
        "question by incorporating the user's clarifying answer. Output ONLY "
        "the rewritten question, nothing else."
    )
    user_prompt = (
        f"Original question: {nl_question}\n"
        f"Clarifying question asked: {clarification_question}\n"
        f"User's answer: {user_answer}\n\n"
        "Rewritten, fully specified question:"
    )
    return llm_client.chat(system_prompt, user_prompt).strip()
