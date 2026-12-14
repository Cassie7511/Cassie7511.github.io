"""The colours an account can wear: names of theme.PALETTE entries, in the order the Accounts page's
colour menu lists them. They live here, apart from money/theme.py (which imports streamlit and
plotly), so money/db.py can check a chosen name without importing the theme. theme re-exports them
as theme.ACCOUNT_COLORS, beside their labels and each type's default."""

ACCOUNT_COLORS: tuple[str, ...] = (
    "lavender", "violet", "pink", "pinkDim", "red", "peach", "amber", "butter", "sage", "mint", "sky",
)
