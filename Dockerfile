FROM openmc/openmc:v0.15.3
# Pinned to the versions in the local image (2026-12-05) so the Cloud Build copy matches it.
RUN pip install --no-cache-dir pyarrow==26.0.1 jupyterlab==4.6.6 matplotlib==3.10.7 pandas==2.3.3
# Interactive notebook charts (notebooks/: plotly figures + ipywidgets selectors), 2026-12-16.
RUN pip install --no-cache-dir plotly==7.2.0 ipywidgets==8.1.9
