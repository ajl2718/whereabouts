# Launch the local evaluation app.
evaluate:
    uv run --extra evaluation streamlit run whereabouts/evaluation/streamlit_app.py --server.address 127.0.0.1 --browser.gatherUsageStats false

# Evaluate a JSON dataset against a reference database.
[positional-arguments]
evaluate-dataset dataset database how="standard" threshold="0.5":
    uv run python -m whereabouts evaluate run "$1" --database "$2" --how "$3" --threshold "$4"
