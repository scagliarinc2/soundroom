python -m venv venv
call .\venv\Scripts\activate.bat
pip install -r requirements.txt	
waitress-serve --host=127.0.0.1 --port=8000 --url-scheme=https app:app
call deactivate
pause