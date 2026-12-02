import os

# Never read the developer's .env during tests (a real API key there would make tests call the model).
os.environ["HEALER_NO_DOTENV"] = "1"
