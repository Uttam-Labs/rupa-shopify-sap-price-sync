from sqlalchemy import create_engine, text
from dotenv import load_dotenv
import os
from sqlalchemy.engine import URL

load_dotenv()

host = os.getenv("DB_HOST")
port = os.getenv("DB_PORT")
name = os.getenv("DB_NAME")
user = os.getenv("DB_USER")
password = os.getenv("DB_PASSWORD")

# url = f"postgresql+psycopg://{user}:{password}@{host}:{port}/{name}"
url = URL.create(
    drivername="postgresql+psycopg",
    username=user,
    password=password,
    host=host,
    port=int(port),
    database=name,
)
engine = create_engine(url)

with engine.connect() as connection:
    result = connection.execute(text("SELECT 1"))
    print("Database connection successful:", result.scalar())