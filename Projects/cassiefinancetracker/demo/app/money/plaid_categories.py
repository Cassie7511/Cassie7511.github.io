"""Plaid's category for a transaction, as one of ours (categories.yaml), for rows no rule matches.

Plaid sends a personal_finance_category with each transaction: a primary ("FOOD_AND_DRINK"), a
detailed one ("FOOD_AND_DRINK_GROCERIES") and how sure it is (confidence_level). The app asks
for the v2 taxonomy (plaid_client.transactions_sync) and stores the detailed category, else the
primary, with the confidence (plaid_sync). Rows stored before then hold only the primary and no
confidence, so they're never mapped.

Only HIGH and VERY_HIGH confidence count; anything less is left for the user, who sees it as a
guess in To sort (`suggestion`). A detailed entry
beats its primary's. Transfers in, other transfers out, loan payments and disbursements, and
Plaid's OTHER are never mapped: Zelle and Venmo money coming in stays visible as Uncategorized,
and the app's own transfer pattern and pairing (money/transfers.py) handle card payments and
moves between accounts. No mapped category is in the transfer group.
"""

from __future__ import annotations

TRUSTED = ("HIGH", "VERY_HIGH")

DETAILED: dict[str, str] = {
    "FOOD_AND_DRINK_GROCERIES": "Groceries",
    "RENT_AND_UTILITIES_RENT": "Rent",
    "GENERAL_SERVICES_INSURANCE": "Insurance",
    "GENERAL_SERVICES_EDUCATION": "Education",
    "GENERAL_SERVICES_AUTOMOTIVE": "Transportation",
    "GOVERNMENT_AND_NON_PROFIT_DONATIONS": "Gifts & Donations",
    "TRANSFER_OUT_INVESTMENT_AND_RETIREMENT_FUNDS": "Investing",
}

PRIMARY: dict[str, str] = {
    "INCOME": "Income",
    "BANK_FEES": "Fees & Interest",
    "ENTERTAINMENT": "Entertainment",
    "FOOD_AND_DRINK": "Dining",
    "GENERAL_MERCHANDISE": "Shopping",
    "HOME_IMPROVEMENT": "Shopping",
    "MEDICAL": "Health",
    "PERSONAL_CARE": "Personal Care",
    "GENERAL_SERVICES": "Other",
    "GOVERNMENT_AND_NON_PROFIT": "Other",
    "TRANSPORTATION": "Transportation",
    "TRAVEL": "Travel",
    "RENT_AND_UTILITIES": "Utilities",
}


def category_for(plaid_category: str | None, confidence: str | None) -> str | None:
    """Our category for Plaid's (a detailed category, or a bare primary from an older row), or
    None when Plaid isn't sure enough or the category isn't one we map."""
    if confidence not in TRUSTED:
        return None
    return suggestion(plaid_category)


def suggestion(plaid_category: str | None) -> str | None:
    """Our category for Plaid's at any confidence, rows with none included: only a guess, which the
    Transactions page's To sort offers and never applies by itself. None when it isn't one we map,
    or there's none (None, or NaN: pandas 3 reads a missing text value as NaN)."""
    if not isinstance(plaid_category, str) or not plaid_category:
        return None
    if plaid_category in DETAILED:
        return DETAILED[plaid_category]
    return next(
        (ours for primary, ours in PRIMARY.items()
         if plaid_category == primary or plaid_category.startswith(primary + "_")),
        None,
    )
