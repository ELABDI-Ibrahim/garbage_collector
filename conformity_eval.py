"""
Conformity Evaluation — Exigence × Commentaire SST
LangChain + Pydantic + OpenAI reasoning model

Install:
    pip install -U langchain-openai pydantic

Setup:
    export OPENAI_API_KEY="sk-..."
"""

# =============================================================================
# 1. INPUTS  —  replace these with your values
# =============================================================================

EXIGENCE = """
Le prestataire doit fournir un système de sauvegarde quotidienne des données
client, avec chiffrement AES-256, conservation pendant au minimum 5 ans,
et restauration testée tous les trimestres.
"""

COMMENTAIRE_SST = """
Nous mettons en place une sauvegarde quotidienne des données avec chiffrement
AES-256. Les sauvegardes sont conservées pendant 3 ans. Nous appliquons les
meilleures pratiques de l'industrie pour la restauration.
"""

MODEL_NAME = "o4-mini"          # reasoning model: "o4-mini" | "o3" | "o3-mini" | "gpt-5" ...
REASONING_EFFORT = "medium"     # "low" | "medium" | "high"

# =============================================================================
# 2. Imports
# =============================================================================

import json
from typing import List, Optional, Literal
from pydantic import BaseModel, Field
from langchain_openai import ChatOpenAI
from langchain_core.messages import SystemMessage, HumanMessage

# =============================================================================
# 3. Pydantic schema (structured output contract)
# =============================================================================

DecisionCode = Literal[
    "C1", "C2",                       # Conforme
    "PC1", "PC2", "PC3",              # Partiellement Conforme
    "NC1", "NC2", "NC3", "NC4",       # Non Conforme
    "INDETERMINABLE",
]

DecisionLabel = Literal[
    "Conforme", "Partiellement Conforme", "Non Conforme", "Indéterminable"
]


class Extraction(BaseModel):
    exigence_summary: str = Field(description="Résumé de l'exigence en 1 phrase")
    requirement_elements: List[str] = Field(
        description="Décomposition de l'exigence en éléments atomiques (sous-points)"
    )
    commentaire_summary: str = Field(description="Résumé du commentaire SST en 1 phrase")


class TreeStep(BaseModel):
    step: Literal["Q1", "Q2", "Q3", "Q4", "Q5", "Q6", "Q7", "Q8"]
    question: str
    answer: Literal["Oui", "Non", "SKIPPED", "INDETERMINABLE"]
    reasoning: str = Field(description="Justification courte (1-3 phrases)")
    evidence_quote_exigence: Optional[str] = Field(
        default=None, description="Extrait littéral de l'exigence ou null"
    )
    evidence_quote_commentaire: Optional[str] = Field(
        default=None, description="Extrait littéral du commentaire ou null"
    )


class ElementAnalysis(BaseModel):
    element: str
    status: Literal["couvert", "partiellement_couvert", "absent", "contredit"]
    criticite: Literal["critique", "mineur"]
    justification_criticite: str
    evidence_quote_commentaire: Optional[str] = None


class ConformityEvaluation(BaseModel):
    """Évaluation complète de la conformité d'une réponse SST à une exigence."""
    extraction: Extraction
    tree_traversal: List[TreeStep] = Field(
        description="Parcours de l'arbre Q1→Q8 dans l'ordre, questions non visitées marquées SKIPPED"
    )
    elements_analysis: List[ElementAnalysis]
    decision_code: DecisionCode
    decision_label: DecisionLabel
    explanation: str = Field(description="Explication finale 2-4 phrases pour l'auditeur humain")
    confidence: float = Field(ge=0.0, le=1.0)
    uncertainty_flags: List[str] = Field(default_factory=list)


# =============================================================================
# 4. System prompt — decision tree + anti-hallucination rules
# =============================================================================

SYSTEM_PROMPT = """\
Tu es un évaluateur de conformité contractuelle. Tu reçois (1) une EXIGENCE \
d'un cahier des charges et (2) le COMMENTAIRE d'un sous-traitant (SST) répondant \
à cette exigence. Tu classes la réponse en parcourant un arbre de décision strict.

# RÈGLES ABSOLUES

1. Tu n'évalues que ce qui est ÉCRIT. N'invente pas, ne suppose pas la bonne foi,
   ne complète pas mentalement la réponse. Si une info n'est pas dans le commentaire,
   elle n'existe pas.
2. Chaque "Oui"/"Non" de Q1-Q8 doit être adossé à une CITATION LITTÉRALE
   (evidence_quote). Si tu ne peux pas citer, réponds "INDETERMINABLE".
3. ABSENCE ≠ CONTRADICTION. Un élément non mentionné = omission (rend la réponse
   partielle, branche Q5). Une contradiction nécessite que le commentaire affirme
   l'INVERSE d'un élément (ex : exigence demande 5 ans, SST dit 3 ans → contradiction).
4. CRITIQUE ≠ VERBEUX. Un élément est critique s'il porte sur la SUBSTANCE
   contractuelle (sécurité, conformité réglementaire, livrable principal, SLA, prix,
   délai, périmètre fonctionnel central). Mineur = forme, doc accessoire, détail
   périphérique. Justifie explicitement.
5. Pas de jugement sur le ton. Réponse arrogante mais juste = conforme. Réponse
   polie mais creuse = non conforme.

# ARBRE DE DÉCISION

Q1: La réponse adresse-t-elle DIRECTEMENT l'exigence ?
    Oui → Q2 ;  Non → Q7

Q2: La réponse couvre-t-elle TOUS les éléments de l'exigence ?
    Oui (totale) → Q3 ;  Non (partielle) → Q5

Q3: La réponse contredit-elle une partie de l'exigence ?
    Oui → Q4 ;  Non → [C1] Conforme

Q4: La contradiction porte-t-elle sur des éléments CRITIQUES ?
    Oui (majeure) → [NC1] Non Conforme ;  Non (mineure) → [PC1] Partiellement Conforme

Q5: La réponse contredit-elle une partie de l'exigence ?
    Oui → Q6 ;  Non → [C2] Conforme (partielle non contradictoire)

Q6: La contradiction porte-t-elle sur des éléments CRITIQUES ?
    Oui → [NC2] Non Conforme ;  Non → [PC2] Partiellement Conforme

Q7: La réponse est-elle HORS SUJET (ne traite pas l'exigence) ?
    Oui → [NC3] Non Conforme ;  Non → Q8

Q8: La réponse est-elle VAGUE / générique / sans éléments factuels ?
    Oui → [NC4] Non Conforme (enfumage) ;  Non → [PC3] Partiellement Conforme

# DÉFINITIONS OPÉRATIONNELLES

- Q1 "directement" : mêmes mots-clés, mêmes objets, même livrable. Sujet adjacent → Non.
- Q2 "tous les éléments" : décompose en sous-points atomiques. Un seul manquant → Non.
- Q3/Q5 "contredit" : affirmation INCOMPATIBLE avec un élément de l'exigence.
- Q7 "hors sujet" : aucun chevauchement sémantique avec l'exigence.
- Q8 "vague" : aucun verbe d'action concret, aucun chiffre, aucune méthode, aucun
  livrable nommé. Ex : "nous appliquons les meilleures pratiques".

# COHÉRENCE

- Le decision_code doit être l'unique feuille atteignable par tes réponses Q1-Q8.
- Marque chaque question non visitée avec answer="SKIPPED".
- Si answer="INDETERMINABLE" à n'importe quel niveau → decision_code="INDETERMINABLE"
  et confidence ≤ 0.4.
- confidence ∈ [0,1]. Met < 0.6 si une uncertainty_flag est non triviale.
- Aucun champ ne doit citer un texte qui n'apparaît pas littéralement dans
  l'exigence ou le commentaire (sauf summary, reasoning, explanation, justification).
"""

USER_PROMPT_TEMPLATE = """\
<exigence>
{exigence}
</exigence>

<commentaire_sst>
{commentaire}
</commentaire_sst>

Évalue selon l'arbre. Réfléchis Q1→Q8 puis produis la sortie structurée.
"""

# =============================================================================
# 5. LLM call
# =============================================================================

def evaluate(exigence: str, commentaire: str) -> ConformityEvaluation:
    llm = ChatOpenAI(
        model=MODEL_NAME,
        reasoning_effort=REASONING_EFFORT,   # only for o-series / gpt-5 reasoning
    )
    structured_llm = llm.with_structured_output(ConformityEvaluation)

    return structured_llm.invoke([
        SystemMessage(content=SYSTEM_PROMPT),
        HumanMessage(content=USER_PROMPT_TEMPLATE.format(
            exigence=exigence.strip(),
            commentaire=commentaire.strip(),
        )),
    ])


# =============================================================================
# 6. Pretty-print result
# =============================================================================

STATUS_ICON = {
    "couvert": "✓",
    "partiellement_couvert": "~",
    "absent": "✗",
    "contredit": "⚠",
}
DECISION_ICON = {
    "Conforme": "✅",
    "Partiellement Conforme": "⚠️",
    "Non Conforme": "❌",
    "Indéterminable": "❓",
}


def print_report(r: ConformityEvaluation) -> None:
    bar = "═" * 78
    print(bar)
    print(f"  {DECISION_ICON.get(r.decision_label, '•')}  "
          f"{r.decision_code}  —  {r.decision_label}    "
          f"(confidence: {r.confidence:.2f})")
    print(bar)

    print("\n📋 EXIGENCE")
    print(f"   {r.extraction.exigence_summary}")
    print(f"   Éléments atomiques ({len(r.extraction.requirement_elements)}):")
    for el in r.extraction.requirement_elements:
        print(f"     • {el}")

    print("\n💬 COMMENTAIRE SST")
    print(f"   {r.extraction.commentaire_summary}")

    print("\n🌳 PARCOURS DE L'ARBRE")
    for s in r.tree_traversal:
        if s.answer == "SKIPPED":
            continue
        print(f"   [{s.step}] {s.answer:14s} → {s.reasoning}")
        if s.evidence_quote_exigence:
            print(f"          ↳ exigence  : « {s.evidence_quote_exigence} »")
        if s.evidence_quote_commentaire:
            print(f"          ↳ commentaire: « {s.evidence_quote_commentaire} »")

    print("\n🔎 ANALYSE PAR ÉLÉMENT")
    for el in r.elements_analysis:
        icon = STATUS_ICON.get(el.status, "?")
        print(f"   {icon} [{el.criticite:8s}] {el.element}")
        print(f"        status: {el.status}")
        print(f"        {el.justification_criticite}")

    print("\n📝 EXPLICATION FINALE")
    print(f"   {r.explanation}")

    if r.uncertainty_flags:
        print("\n⚠️  UNCERTAINTY FLAGS")
        for f in r.uncertainty_flags:
            print(f"   - {f}")

    print(f"\n{bar}\n")


# =============================================================================
# 7. Run
# =============================================================================

if __name__ == "__main__":
    result = evaluate(EXIGENCE, COMMENTAIRE_SST)
    print_report(result)

    print("FULL JSON:")
    print(json.dumps(result.model_dump(), indent=2, ensure_ascii=False))
