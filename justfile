# Launch the local evaluation app.
evaluate:
    uv run --extra evaluation streamlit run whereabouts/evaluation/streamlit_app.py --server.address 127.0.0.1 --browser.gatherUsageStats false
