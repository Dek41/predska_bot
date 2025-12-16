# config.py
import os
from dotenv import load_dotenv

# Загружаем переменные окружения из .env файла
load_dotenv()


class Config:
    # Обязательные секретные данные - из переменных окружения
    BOT_TOKEN = os.getenv('BOT_TOKEN')

    # Настройки приложения (можно оставить здесь или тоже вынести в .env)
    DB_NAME = os.getenv('DB_NAME', "prediction_bot.db")
    USE_NEURAL_NETWORK = os.getenv('USE_NEURAL_NETWORK', 'False').lower() == 'true'

    # Константы (можно оставить здесь)
    SENDING_HOURS = list(range(9, 21))
    SENDING_MINUTES = [0, 30]
    MAX_INPUT_LENGTH = 800
    MAX_QUESTION_LENGTH = 500
    MAX_MESSAGE_LENGTH = 4096
    RATE_LIMIT_PREDICTION = 30