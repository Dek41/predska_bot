import asyncio
import logging
import random
import html
import json
from datetime import datetime, timedelta
from typing import List, Dict, Any, Optional, Tuple
from aiogram import Dispatcher, Bot, F, types
from aiogram.filters import CommandStart, Command
from aiogram.types import Message, InlineKeyboardButton, CallbackQuery
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
import aiosqlite
from config import Config
import logging

# Проверка, что токен загружен
if not Config.BOT_TOKEN:
    logging.error("BOT_TOKEN не найден! Проверьте файл .env")
    exit(1)

# Использование конфига
bot = Bot(token=Config.BOT_TOKEN)
#из файла


logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler("bot.log", encoding='utf-8'),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)

bot = Bot(Config.BOT_TOKEN)
storage = MemoryStorage()
dp = Dispatcher(storage=storage)
user_last_request = {}


class UserStates(StatesGroup):
    waiting_for_prediction_input = State()
    answering_questionnaire = State()
    editing_question = State()
    waiting_for_user_id_to_ban = State()
    waiting_for_ban_reason = State()
    admin_editing_question_type = State()
    admin_editing_question_options = State()
    selecting_send_time = State()


class UserContext:
    def __init__(self, telegram_id: int, db_user_id: int,
                 username: str = None, first_name: str = None, is_banned: bool = False):
        self.telegram_id = telegram_id
        self.db_user_id = db_user_id
        self.username = username
        self.first_name = first_name
        self.is_banned = is_banned
        self._answers = None
        self._subscription_status = None
        self._send_time = None
        self._is_admin = None
        self._last_cache_update = datetime.now()

    def invalidate_cache(self):
        self._answers = None
        self._subscription_status = None
        self._send_time = None
        self._is_admin = None
        self._last_cache_update = datetime.now()

    def is_cache_expired(self):
        return (datetime.now() - self._last_cache_update).seconds > 60


class UserData:
    @staticmethod
    async def get_or_create(telegram_id: int, username: str = None,
                            first_name: str = None) -> Tuple[int, bool]:
        try:
            async with aiosqlite.connect(Config.DB_NAME) as db:
                cursor = await db.execute(
                    'SELECT id, is_banned FROM users WHERE telegram_id = ?',
                    (telegram_id,)
                )
                user = await cursor.fetchone()

                if user:
                    user_id = user[0]
                    await db.execute(
                        '''UPDATE users SET username = ?, first_name = ?
                           WHERE id = ? AND (username != ? OR first_name != ? OR username IS NULL OR first_name IS NULL)''',
                        (username, first_name, user_id, username, first_name)
                    )
                    await db.commit()
                    return user_id, user[1] == 1

                await db.execute(
                    '''INSERT INTO users (telegram_id, username, first_name, created_at) 
                       VALUES (?, ?, ?, ?)''',
                    (telegram_id, username, first_name, datetime.now().isoformat())
                )
                await db.commit()

                cursor = await db.execute(
                    'SELECT id FROM users WHERE telegram_id = ?',
                    (telegram_id,)
                )
                user_id = (await cursor.fetchone())[0]

                await db.execute(
                    'INSERT OR IGNORE INTO settings (user_id, daily_time) VALUES (?, ?)',
                    (user_id, '09:00')
                )
                await db.commit()
                return user_id, False
        except Exception as e:
            logger.error(f"Ошибка в get_or_create: {e}")
            raise

    @staticmethod
    async def update_user_info(user_id: int, username: str = None, first_name: str = None):
        try:
            async with aiosqlite.connect(Config.DB_NAME) as db:
                await db.execute(
                    '''UPDATE users SET username = ?, first_name = ? WHERE id = ?''',
                    (username, first_name, user_id)
                )
                await db.commit()
        except Exception as e:
            logger.error(f"Ошибка в update_user_info: {e}")
            raise

    @staticmethod
    async def is_admin(user_id: int) -> bool:
        try:
            async with aiosqlite.connect(Config.DB_NAME) as db:
                cursor = await db.execute(
                    'SELECT 1 FROM admins WHERE user_id = ?',
                    (user_id,)
                )
                return await cursor.fetchone() is not None
        except Exception as e:
            logger.error(f"Ошибка в is_admin: {e}")
            return False

    @staticmethod
    async def get_subscription_status(user_id: int) -> bool:
        try:
            async with aiosqlite.connect(Config.DB_NAME) as db:
                cursor = await db.execute(
                    'SELECT has_subscription FROM users WHERE id = ?',
                    (user_id,)
                )
                result = await cursor.fetchone()
                return result[0] == 1 if result else True
        except Exception as e:
            logger.error(f"Ошибка в get_subscription_status: {e}")
            return True

    @staticmethod
    async def update_subscription(user_id: int, has_subscription: bool):
        try:
            async with aiosqlite.connect(Config.DB_NAME) as db:
                await db.execute(
                    'UPDATE users SET has_subscription = ? WHERE id = ?',
                    (1 if has_subscription else 0, user_id)
                )
                await db.commit()
        except Exception as e:
            logger.error(f"Ошибка в update_subscription: {e}")
            raise

    @staticmethod
    async def get_send_time(user_id: int) -> str:
        try:
            async with aiosqlite.connect(Config.DB_NAME) as db:
                cursor = await db.execute(
                    'SELECT daily_time FROM settings WHERE user_id = ?',
                    (user_id,)
                )
                result = await cursor.fetchone()
                return result[0] if result else "09:00"
        except Exception as e:
            logger.error(f"Ошибка в get_send_time: {e}")
            return "09:00"

    @staticmethod
    async def update_send_time(user_id: int, send_time: str) -> Tuple[bool, str]:
        try:
            if ':' not in send_time:
                try:
                    hour = int(send_time)
                    if 9 <= hour <= 20:
                        formatted_time = f"{hour:02d}:00"
                    else:
                        return False, "Время должно быть между 09:00 и 20:59"
                except ValueError:
                    return False, "Используйте формат ЧЧ:ММ"
            else:
                parts = send_time.split(':')
                if len(parts) != 2:
                    return False, "Используйте формат ЧЧ:ММ"

                hour = int(parts[0])
                minute = int(parts[1])

                if hour < 9 or hour > 20:
                    return False, "Время должно быть между 09:00 и 20:59"

                if minute not in [0, 30]:
                    minute = 0

                formatted_time = f"{hour:02d}:{minute:02d}"

            async with aiosqlite.connect(Config.DB_NAME) as db:
                await db.execute(
                    'UPDATE settings SET daily_time = ? WHERE user_id = ?',
                    (formatted_time, user_id)
                )
                await db.commit()
            return True, f"Время рассылки изменено на {formatted_time}"
        except Exception as e:
            logger.error(f"Ошибка в update_send_time: {e}")
            return False, f"Произошла ошибка: {e}"

    @staticmethod
    async def get_prediction_history(user_id: int, limit: int = 50) -> List[Dict[str, Any]]:
        try:
            async with aiosqlite.connect(Config.DB_NAME) as db:
                cursor = await db.execute(
                    '''SELECT text, created_at, is_personalized, is_daily, user_input
                       FROM predictions WHERE user_id = ?
                       ORDER BY created_at DESC LIMIT ?''',
                    (user_id, limit)
                )
                rows = await cursor.fetchall()

                history = []
                for row in rows:
                    date_str = row[1]
                    if date_str and 'T' in date_str:
                        date_str = date_str.replace('T', ' ')

                    prediction_type = "ежедневное" if row[3] == 1 else "персонализированное" if row[2] == 1 else "по анкете"

                    history.append({
                        "text": html.unescape(row[0]),
                        "date": date_str[:16] if date_str else "Неизвестно",
                        "type": prediction_type,
                        "user_input": html.unescape(row[4]) if row[4] else None
                    })
                return history
        except Exception as e:
            logger.error(f"Ошибка в get_prediction_history: {e}")
            return []


class QuestionnaireData:
    @staticmethod
    async def get_questions() -> List[Dict[str, Any]]:
        try:
            async with aiosqlite.connect(Config.DB_NAME) as db:
                cursor = await db.execute(
                    '''SELECT id, question_text, question_type, options, order_index
                       FROM profile_questions ORDER BY order_index'''
                )
                rows = await cursor.fetchall()

                questions = []
                for row in rows:
                    question = {
                        "id": row[0],
                        "text": row[1],
                        "type": row[2],
                        "order_index": row[4]
                    }
                    if row[3]:
                        try:
                            question["options"] = json.loads(row[3])
                        except json.JSONDecodeError:
                            question["options"] = []
                    questions.append(question)
                return questions
        except Exception as e:
            logger.error(f"Ошибка в get_questions: {e}")
            return []

    @staticmethod
    async def get_question_by_id(question_id: int) -> Optional[Dict[str, Any]]:
        try:
            async with aiosqlite.connect(Config.DB_NAME) as db:
                cursor = await db.execute(
                    '''SELECT id, question_text, question_type, options, order_index
                       FROM profile_questions WHERE id = ?''',
                    (question_id,)
                )
                row = await cursor.fetchone()

                if row:
                    question = {
                        "id": row[0],
                        "text": row[1],
                        "type": row[2],
                        "order_index": row[4]
                    }
                    if row[3]:
                        try:
                            question["options"] = json.loads(row[3])
                        except json.JSONDecodeError:
                            question["options"] = []
                    return question
                return None
        except Exception as e:
            logger.error(f"Ошибка в get_question_by_id: {e}")
            return None

    @staticmethod
    async def save_answers(user_id: int, answers: dict):
        try:
            async with aiosqlite.connect(Config.DB_NAME) as db:
                for question_id, answer in answers.items():
                    if isinstance(answer, (int, float)):
                        answer_text = str(answer)
                        answer_type = 'number'
                    elif isinstance(answer, bool):
                        answer_text = '1' if answer else '0'
                        answer_type = 'boolean'
                    else:
                        answer_text = str(answer)
                        answer_type = 'text'

                    await db.execute(
                        'DELETE FROM profile_answers WHERE user_id = ? AND question_id = ?',
                        (user_id, question_id)
                    )

                    await db.execute(
                        '''INSERT INTO profile_answers (user_id, question_id, answer_text, answer_type) 
                           VALUES (?, ?, ?, ?)''',
                        (user_id, question_id, answer_text, answer_type)
                    )
                await db.commit()
        except Exception as e:
            logger.error(f"Ошибка в save_answers: {e}")
            raise

    @staticmethod
    async def get_user_answers(user_id: int) -> Dict[int, Any]:
        try:
            async with aiosqlite.connect(Config.DB_NAME) as db:
                cursor = await db.execute(
                    '''SELECT pa.question_id, pa.answer_text, pa.answer_type 
                       FROM profile_answers pa WHERE pa.user_id = ?''',
                    (user_id,)
                )
                rows = await cursor.fetchall()

                answers = {}
                for row in rows:
                    question_id = row[0]
                    answer_text = row[1]
                    answer_type = row[2]

                    if answer_type == 'number':
                        try:
                            if '.' in answer_text:
                                answers[question_id] = float(answer_text)
                            else:
                                answers[question_id] = int(answer_text)
                        except ValueError:
                            answers[question_id] = answer_text
                    elif answer_type == 'boolean':
                        answers[question_id] = answer_text == '1'
                    else:
                        answers[question_id] = answer_text
                return answers
        except Exception as e:
            logger.error(f"Ошибка в get_user_answers: {e}")
            return {}

    @staticmethod
    async def delete_question(question_id: int) -> bool:
        try:
            async with aiosqlite.connect(Config.DB_NAME) as db:
                cursor = await db.execute(
                    'SELECT order_index FROM profile_questions WHERE id = ?',
                    (question_id,)
                )
                result = await cursor.fetchone()
                if not result:
                    return False

                deleted_order_index = result[0]

                await db.execute(
                    'DELETE FROM profile_questions WHERE id = ?',
                    (question_id,)
                )
                await db.execute(
                    'DELETE FROM profile_answers WHERE question_id = ?',
                    (question_id,)
                )

                await db.execute(
                    'UPDATE profile_questions SET order_index = order_index - 1 WHERE order_index > ?',
                    (deleted_order_index,)
                )

                await db.commit()
                return True
        except Exception as e:
            logger.error(f"Ошибка в delete_question: {e}")
            raise

    @staticmethod
    async def add_question(question_text: str, question_type: str, options: List[str] = None,
                           order_index: int = None) -> int:
        try:
            async with aiosqlite.connect(Config.DB_NAME) as db:
                if order_index is None:
                    cursor = await db.execute(
                        'SELECT MAX(order_index) FROM profile_questions'
                    )
                    result = await cursor.fetchone()
                    order_index = (result[0] or 0) + 1

                options_json = json.dumps(options) if options else None

                await db.execute(
                    '''INSERT INTO profile_questions 
                       (question_text, question_type, options, order_index, created_at) 
                       VALUES (?, ?, ?, ?, ?)''',
                    (question_text, question_type, options_json, order_index, datetime.now().isoformat())
                )
                await db.commit()

                cursor = await db.execute('SELECT last_insert_rowid()')
                return (await cursor.fetchone())[0]
        except Exception as e:
            logger.error(f"Ошибка в add_question: {e}")
            raise

    @staticmethod
    async def update_question_type(question_id: int, question_type: str) -> bool:
        try:
            async with aiosqlite.connect(Config.DB_NAME) as db:
                await db.execute(
                    'UPDATE profile_questions SET question_type = ? WHERE id = ?',
                    (question_type, question_id)
                )
                await db.commit()
                return True
        except Exception as e:
            logger.error(f"Ошибка в update_question_type: {e}")
            return False

    @staticmethod
    async def update_question_options(question_id: int, options: List[str]) -> bool:
        try:
            options_json = json.dumps(options) if options else None
            async with aiosqlite.connect(Config.DB_NAME) as db:
                await db.execute(
                    'UPDATE profile_questions SET options = ? WHERE id = ?',
                    (options_json, question_id)
                )
                await db.commit()
                return True
        except Exception as e:
            logger.error(f"Ошибка в update_question_options: {e}")
            return False

    @staticmethod
    async def update_question_text(question_id: int, new_text: str) -> bool:
        try:
            async with aiosqlite.connect(Config.DB_NAME) as db:
                await db.execute(
                    'UPDATE profile_questions SET question_text = ? WHERE id = ?',
                    (html.escape(new_text), question_id)
                )
                await db.commit()
                return True
        except Exception as e:
            logger.error(f"Ошибка в update_question_text: {e}")
            return False

    @staticmethod
    async def reorder_questions() -> bool:
        try:
            async with aiosqlite.connect(Config.DB_NAME) as db:
                cursor = await db.execute(
                    'SELECT id FROM profile_questions ORDER BY order_index'
                )
                questions = await cursor.fetchall()

                for index, (question_id,) in enumerate(questions, 1):
                    await db.execute(
                        'UPDATE profile_questions SET order_index = ? WHERE id = ?',
                        (index, question_id)
                    )
                await db.commit()
                return True
        except Exception as e:
            logger.error(f"Ошибка в reorder_questions: {e}")
            return False


class PredictionData:
    @staticmethod
    async def save(user_id: int, text: str, is_personalized: bool = False,
                   is_daily: bool = False, user_input: str = None):
        try:
            if len(text) > Config.MAX_MESSAGE_LENGTH:
                text = text[:Config.MAX_MESSAGE_LENGTH - 100] + "..."

            async with aiosqlite.connect(Config.DB_NAME) as db:
                await db.execute(
                    '''INSERT INTO predictions 
                       (user_id, text, is_personalized, is_daily, user_input, created_at) 
                       VALUES (?, ?, ?, ?, ?, ?)''',
                    (user_id, html.escape(text),
                     1 if is_personalized else 0,
                     1 if is_daily else 0,
                     html.escape(user_input) if user_input else None,
                     datetime.now().isoformat())
                )
                await db.commit()
        except Exception as e:
            logger.error(f"Ошибка в PredictionData.save: {e}")
            raise


class AdminData:
    @staticmethod
    async def get_all_users() -> List[Dict[str, Any]]:
        try:
            async with aiosqlite.connect(Config.DB_NAME) as db:
                cursor = await db.execute(
                    '''SELECT u.id, u.telegram_id, u.username, u.created_at, 
                              u.is_banned, u.has_subscription,
                              s.daily_time,
                              COUNT(p.id) as predictions_count,
                              COUNT(pa.id) as answers_count
                       FROM users u
                       LEFT JOIN settings s ON u.id = s.user_id
                       LEFT JOIN predictions p ON u.id = p.user_id
                       LEFT JOIN profile_answers pa ON u.id = pa.user_id
                       GROUP BY u.id
                       ORDER BY u.created_at DESC
                       LIMIT 100'''
                )
                rows = await cursor.fetchall()

                users = []
                for row in rows:
                    users.append({
                        "id": row[0],
                        "telegram_id": row[1],
                        "username": html.escape(row[2] or "Без имени"),
                        "created_at": row[3][:10] if row[3] else "Неизвестно",
                        "is_banned": row[4] == 1,
                        "has_subscription": row[5] == 1,
                        "daily_time": row[6] or "09:00",
                        "predictions_count": row[7],
                        "answers_count": row[8]
                    })
                return users
        except Exception as e:
            logger.error(f"Ошибка в get_all_users: {e}")
            return []

    @staticmethod
    async def ban_user(user_id: int, reason: str = "Нарушение правил"):
        try:
            async with aiosqlite.connect(Config.DB_NAME) as db:
                await db.execute(
                    'UPDATE users SET is_banned = 1 WHERE id = ?',
                    (user_id,)
                )
                await db.execute(
                    '''INSERT INTO bans (user_id, reason, banned_at) VALUES (?, ?, ?)''',
                    (user_id, html.escape(reason), datetime.now().isoformat())
                )
                await db.commit()
        except Exception as e:
            logger.error(f"Ошибка в ban_user: {e}")
            raise

    @staticmethod
    async def add_admin(user_id: int):
        try:
            async with aiosqlite.connect(Config.DB_NAME) as db:
                await db.execute(
                    'INSERT OR IGNORE INTO admins (user_id) VALUES (?)',
                    (user_id,)
                )
                await db.commit()
        except Exception as e:
            logger.error(f"Ошибка в add_admin: {e}")
            raise

    @staticmethod
    async def remove_admin(user_id: int):
        try:
            async with aiosqlite.connect(Config.DB_NAME) as db:
                await db.execute(
                    'DELETE FROM admins WHERE user_id = ?',
                    (user_id,)
                )
                await db.commit()
        except Exception as e:
            logger.error(f"Ошибка в remove_admin: {e}")
            raise


class SchedulerData:
    @staticmethod
    async def get_users_for_sending(hour: int, minute: int = 0) -> List[Dict[str, Any]]:
        try:
            async with aiosqlite.connect(Config.DB_NAME) as db:
                time_str = f"{hour:02d}:{minute:02d}"
                cursor = await db.execute(
                    '''SELECT u.id, u.telegram_id, s.daily_time
                       FROM users u JOIN settings s ON u.id = s.user_id
                       WHERE u.has_subscription = 1 
                         AND u.is_banned = 0
                         AND s.daily_time = ?''',
                    (time_str,)
                )
                rows = await cursor.fetchall()

                users_with_answers = []
                for row in rows:
                    user_id = row[0]
                    telegram_id = row[1]
                    daily_time = row[2]

                    answers = await QuestionnaireData.get_user_answers(user_id)
                    if answers:
                        users_with_answers.append({
                            "user_id": user_id,
                            "telegram_id": telegram_id,
                            "daily_time": daily_time,
                            "answers": answers
                        })
                return users_with_answers
        except Exception as e:
            logger.error(f"Ошибка в get_users_for_sending: {e}")
            return []


class NeuralNetworkService:
    """Заглушка для нейросети - будет заменена на реальную интеграцию"""
    @staticmethod
    async def generate_prediction_from_text(user_input: str) -> str:
        try:
            if Config.USE_NEURAL_NETWORK:
                # TODO: Реальная интеграция с нейросетью
                pass

            positive_keywords = ['удача', 'счастье', 'успех', 'везение', 'победа', 'радость', 'любовь', 'деньги']
            negative_keywords = ['проблема', 'беда', 'неудача', 'провал', 'грусть', 'болезнь', 'ссора', 'потеря']

            user_input_lower = user_input.lower()
            positive_count = sum(1 for keyword in positive_keywords if keyword in user_input_lower)
            negative_count = sum(1 for keyword in negative_keywords if keyword in user_input_lower)

            if positive_count > negative_count:
                return "Нейросеть проанализировала ваш запрос и обнаружила позитивные сигналы. Вас ждут прекрасные события."
            elif negative_count > positive_count:
                return "Нейросеть проанализировала ваш запрос и рекомендует проявить терпение. Скоро наступит светлая полоса."
            else:
                if len(user_input) > 100:
                    return "Нейросеть проанализировала ваш подробный запрос и предсказывает интересные повороты событий."
                else:
                    return "На основе вашего запроса нейросеть предсказывает позитивные изменения."
        except Exception as e:
            logger.error(f"Ошибка в нейросети: {e}")
            return "Нейросеть временно недоступна."

    @staticmethod
    async def generate_prediction_from_answers(answers: Dict[int, Any]) -> str:
        try:
            if not answers:
                return "Заполните анкету, чтобы получать персонализированные предсказания!"

            if Config.USE_NEURAL_NETWORK:
                # TODO: Реальная интеграция с нейросетью для ответов анкеты
                pass

            positive_answers = sum(1 for answer in answers.values()
                                   if (isinstance(answer, bool) and answer) or
                                   (isinstance(answer, int) and answer > 3))
            total_answers = len(answers)

            if positive_answers / total_answers > 0.7:
                return "На основе ваших ответов нейросеть предсказывает очень позитивный период в вашей жизни."
            elif positive_answers / total_answers > 0.4:
                return "Анализ ваших ответов показывает сбалансированный подход к жизни."
            else:
                return "Ваши ответы указывают на некоторую осторожность. Нейросеть рекомендует сосредоточиться на целях."
        except Exception as e:
            logger.error(f"Ошибка при генерации предсказания из ответов: {e}")
            return "Произошла ошибка при анализе ваших ответов."


class ValidationService:
    @staticmethod
    def validate_text(text: str, max_length: int = Config.MAX_INPUT_LENGTH) -> Tuple[bool, str]:
        if not text or not text.strip():
            return False, "Текст не может быть пустым"
        if len(text) > max_length:
            return False, f"Текст слишком длинный. Максимум {max_length} символов"
        return True, ""

    @staticmethod
    def validate_user_id(user_id_str: str) -> Tuple[bool, Optional[int]]:
        try:
            user_id = int(user_id_str)
            if user_id <= 0:
                return False, None
            return True, user_id
        except ValueError:
            return False, None

    @staticmethod
    def validate_time_format(time_str: str) -> Tuple[bool, str]:
        try:
            if ':' not in time_str:
                try:
                    hour = int(time_str)
                    if 9 <= hour <= 20:
                        return True, f"{hour:02d}:00"
                    else:
                        return False, "Время должно быть между 09:00 и 20:59"
                except ValueError:
                    return False, "Используйте формат ЧЧ:ММ"

            parts = time_str.split(':')
            if len(parts) != 2:
                return False, "Используйте формат ЧЧ:ММ"

            hour = int(parts[0])
            minute = int(parts[1])

            if hour < 9 or hour > 20:
                return False, "Время должно быть между 09:00 и 20:59"
            if minute not in [0, 30]:
                return False, "Минуты должны быть 00 или 30"

            return True, f"{hour:02d}:{minute:02d}"
        except ValueError:
            return False, "Время должно быть числом"


class PredictionService:
    @staticmethod
    async def generate_prediction(context: UserContext, user_input: str = None,
                                  is_from_questionnaire: bool = False,
                                  is_daily: bool = False) -> str:
        try:
            if not UserService.check_rate_limit(context.telegram_id):
                return "Пожалуйста, подождите немного перед следующим запросом."

            if user_input and not is_from_questionnaire and not is_daily:
                is_valid, error = ValidationService.validate_text(user_input)
                if not is_valid:
                    return f"Ошибка: {error}"

                result = await NeuralNetworkService.generate_prediction_from_text(user_input)
                await PredictionData.save(context.db_user_id, result, is_personalized=True,
                                          is_daily=False, user_input=user_input)
            elif is_daily:
                answers = await QuestionnaireData.get_user_answers(context.db_user_id)

                if not answers:
                    predictions = [
                        "Сегодня вас ждет удача!",
                        "Вас ожидают приятные сюрпризы",
                        "Будьте внимательны к деталям",
                        "Новые возможности на горизонте",
                        "Отличный день для начинаний"
                    ]
                    result = random.choice(predictions)
                    await PredictionData.save(context.db_user_id, result, is_personalized=False,
                                              is_daily=True, user_input=None)
                else:
                    result = await NeuralNetworkService.generate_prediction_from_answers(answers)
                    await PredictionData.save(context.db_user_id, result, is_personalized=False,
                                              is_daily=True, user_input=None)
            elif is_from_questionnaire:
                answers = await QuestionnaireData.get_user_answers(context.db_user_id)
                result = await NeuralNetworkService.generate_prediction_from_answers(answers)
                await PredictionData.save(context.db_user_id, result, is_personalized=False,
                                          is_daily=False, user_input=None)
            else:
                answers = await QuestionnaireData.get_user_answers(context.db_user_id)
                if answers:
                    result = await NeuralNetworkService.generate_prediction_from_answers(answers)
                else:
                    predictions = [
                        "Сегодня вас ждет удача!",
                        "Вас ожидают приятные сюрпризы",
                        "Будьте внимательны к деталям",
                        "Новые возможности на горизонте",
                        "Отличный день для начинаний"
                    ]
                    result = random.choice(predictions)

                await PredictionData.save(context.db_user_id, result, is_personalized=False,
                                          is_daily=False, user_input=None)
            return result
        except Exception as e:
            logger.error(f"Ошибка в generate_prediction: {e}")
            return "Произошла ошибка при генерации предсказания"


class UserService:
    @staticmethod
    async def get_user_context(telegram_id: int) -> Optional[UserContext]:
        try:
            db_user_id, is_banned = await UserData.get_or_create(telegram_id)

            async with aiosqlite.connect(Config.DB_NAME) as db:
                cursor = await db.execute(
                    '''SELECT username, first_name FROM users WHERE id = ?''',
                    (db_user_id,)
                )
                result = await cursor.fetchone()
                username = result[0] if result else None
                first_name = result[1] if result else None

            return UserContext(
                telegram_id=telegram_id,
                db_user_id=db_user_id,
                username=username,
                first_name=first_name,
                is_banned=is_banned
            )
        except Exception as e:
            logger.error(f"Ошибка в get_user_context: {e}")
            return None

    @staticmethod
    async def ensure_user_context(message_or_callback) -> Optional[UserContext]:
        try:
            if isinstance(message_or_callback, Message):
                user = message_or_callback.from_user
            elif isinstance(message_or_callback, CallbackQuery):
                user = message_or_callback.from_user
            else:
                return None

            context = await UserService.get_user_context(user.id)
            if context and (user.username != context.username or user.first_name != context.first_name):
                await UserData.update_user_info(context.db_user_id, user.username, user.first_name)
                context.invalidate_cache()
                context = await UserService.get_user_context(user.id)

            if context and context.is_cache_expired():
                context.invalidate_cache()
            return context
        except Exception as e:
            logger.error(f"Ошибка в ensure_user_context: {e}")
            return None

    @staticmethod
    async def check_and_handle_banned(context: UserContext, message: Message) -> bool:
        if context.is_banned:
            await message.answer("К сожалению, вы забанены администратором")
            return True
        return False

    @staticmethod
    async def check_admin_permission(context: UserContext) -> bool:
        if context._is_admin is None or context.is_cache_expired():
            context._is_admin = await UserData.is_admin(context.db_user_id)
        return context._is_admin

    @staticmethod
    async def get_user_settings(context: UserContext) -> Tuple[bool, str]:
        try:
            if context._subscription_status is None or context.is_cache_expired():
                context._subscription_status = await UserData.get_subscription_status(context.db_user_id)

            if context._send_time is None or context.is_cache_expired():
                context._send_time = await UserData.get_send_time(context.db_user_id)

            return context._subscription_status, context._send_time
        except Exception as e:
            logger.error(f"Ошибка в get_user_settings: {e}")
            return True, "09:00"

    @staticmethod
    def check_rate_limit(telegram_id: int) -> bool:
        now = datetime.now()
        if telegram_id in user_last_request:
            last_request = user_last_request[telegram_id]
            if (now - last_request).seconds < Config.RATE_LIMIT_PREDICTION:
                return False
        user_last_request[telegram_id] = now
        return True

    @staticmethod
    async def safe_delete_message(chat_id: int, message_id: int):
        if chat_id is None:
            return

        try:
            await bot.delete_message(chat_id=chat_id, message_id=message_id)
        except TelegramBadRequest as e:
            if "message to delete not found" not in str(e).lower():
                logger.debug(f"Не удалось удалить сообщение {message_id}: {e}")
        except TelegramForbiddenError:
            logger.debug(f"Нет прав для удаления сообщения {message_id}")
        except Exception as e:
            logger.debug(f"Ошибка при удалении сообщения {message_id}: {e}")


class InterfaceService:
    @staticmethod
    async def show_main_menu(context: UserContext, message_or_callback):
        try:
            if isinstance(message_or_callback, Message):
                if await UserService.check_and_handle_banned(context, message_or_callback):
                    return
                message = message_or_callback
            else:
                if await UserService.check_and_handle_banned(context, message_or_callback.message):
                    return
                message = message_or_callback.message

            builder = InlineKeyboardBuilder()
            is_admin = await UserService.check_admin_permission(context)

            builder.add(
                InlineKeyboardButton(text='Предсказание по анкете', callback_data='menu:prediction'),
                InlineKeyboardButton(text='Персонализированное предсказание', callback_data='menu:personal'),
                InlineKeyboardButton(text='Настройки', callback_data='menu:settings')
            )

            if is_admin:
                builder.add(InlineKeyboardButton(text='Админ панель', callback_data='menu:admin'))

            builder.adjust(1)

            greeting = f"Привет"
            if context.first_name:
                greeting += f", {context.first_name}"
            greeting += "! Что ты хочешь?"

            await message.answer(greeting, reply_markup=builder.as_markup())
        except Exception as e:
            logger.error(f"Ошибка в show_main_menu: {e}")
            if isinstance(message_or_callback, Message):
                await message_or_callback.answer("Произошла ошибка при загрузке меню")

    @staticmethod
    async def show_settings_menu(context: UserContext, callback: CallbackQuery):
        try:
            has_subscription, current_time = await UserService.get_user_settings(context)

            builder = InlineKeyboardBuilder()
            if has_subscription:
                builder.add(
                    InlineKeyboardButton(text='Отказаться от рассылки', callback_data='settings:unsubscribe'),
                    InlineKeyboardButton(text='Изменить анкету', callback_data='settings:editquestionnaire'),
                    InlineKeyboardButton(text=f'Изменить время ({current_time})', callback_data='settings:changetime'),
                    InlineKeyboardButton(text='История предсказаний', callback_data='settings:history'),
                    InlineKeyboardButton(text='Назад', callback_data='settings:back')
                )
                builder.adjust(1)
            else:
                builder.add(
                    InlineKeyboardButton(text='Подписаться на рассылку', callback_data='settings:subscribe'),
                    InlineKeyboardButton(text='Изменить анкету', callback_data='settings:editquestionnaire'),
                    InlineKeyboardButton(text='История предсказаний', callback_data='settings:history'),
                    InlineKeyboardButton(text='Назад', callback_data='settings:back')
                )
                builder.adjust(1)

            await UserService.safe_delete_message(context.telegram_id, callback.message.message_id)

            status_text = "активна" if has_subscription else "неактивна"
            await callback.message.answer(
                f"Настройки:\nПодписка: {status_text}\nТекущее время отправки: {current_time}",
                reply_markup=builder.as_markup()
            )
        except Exception as e:
            logger.error(f"Ошибка в show_settings_menu: {e}")
            await callback.answer("Произошла ошибка", show_alert=True)

    @staticmethod
    async def show_admin_menu(context: UserContext, callback_or_message):
        try:
            if not await UserService.check_admin_permission(context):
                if isinstance(callback_or_message, CallbackQuery):
                    await callback_or_message.message.answer("У вас нет прав администратора")
                else:
                    await callback_or_message.answer("У вас нет прав администратора")
                return

            builder = InlineKeyboardBuilder()
            builder.add(
                InlineKeyboardButton(text='Список пользователей', callback_data='admin:users'),
                InlineKeyboardButton(text='Изменить вопросы анкеты', callback_data='admin:questions'),
                InlineKeyboardButton(text='Забанить пользователя', callback_data='admin:ban'),
                InlineKeyboardButton(text='Команды админа', callback_data='admin:commands'),
                InlineKeyboardButton(text='Назад', callback_data='admin:back')
            )
            builder.adjust(1)

            if isinstance(callback_or_message, CallbackQuery):
                await UserService.safe_delete_message(context.telegram_id, callback_or_message.message.message_id)
                await callback_or_message.message.answer("Админ панель:", reply_markup=builder.as_markup())
            else:
                await callback_or_message.answer("Админ панель:", reply_markup=builder.as_markup())
        except Exception as e:
            logger.error(f"Ошибка в show_admin_menu: {e}")
            if isinstance(callback_or_message, CallbackQuery):
                await callback_or_message.answer("Произошла ошибка", show_alert=True)
            else:
                await callback_or_message.answer("Произошла ошибка")

    @staticmethod
    async def show_time_selection_menu(callback: CallbackQuery, current_time: str):
        try:
            current_hour = 9
            current_minute = 0
            try:
                if current_time and ':' in current_time:
                    parts = current_time.split(':')
                    if len(parts) == 2:
                        current_hour = int(parts[0])
                        current_minute = int(parts[1])
                        if current_minute not in [0, 30]:
                            current_minute = 0
                    elif current_time:
                        current_hour = int(current_time)
                        current_minute = 0
            except (ValueError, IndexError, AttributeError):
                current_hour = 9
                current_minute = 0

            builder = InlineKeyboardBuilder()
            times = []
            for hour in range(9, 21):
                for minute in [0, 30]:
                    times.append(f"{hour:02d}:{minute:02d}")

            for i in range(0, len(times), 3):
                row_times = times[i:i + 3]
                for time_str in row_times:
                    try:
                        hour = int(time_str.split(':')[0])
                        minute = int(time_str.split(':')[1])
                        is_selected = (hour == current_hour and minute == current_minute)
                    except (ValueError, IndexError):
                        is_selected = False

                    callback_data = f"time:{hour:02d}:{minute:02d}"
                    button_text = f"✓ {time_str}" if is_selected else time_str
                    builder.add(InlineKeyboardButton(text=button_text, callback_data=callback_data))

            builder.add(InlineKeyboardButton(text='Назад', callback_data='settings:back'))
            builder.adjust(3)

            await UserService.safe_delete_message(callback.from_user.id, callback.message.message_id)

            await callback.message.answer(
                f"Выберите время рассылки предсказаний:\n"
                f"Текущее: {current_time}\n"
                f"Доступное время: 09:00 - 20:30, каждые 30 минут",
                reply_markup=builder.as_markup()
            )
        except Exception as e:
            logger.error(f"Ошибка в show_time_selection_menu: {e}")
            await callback.answer("Произошла ошибка", show_alert=True)


class QuestionnaireService:
    @staticmethod
    async def start_questionnaire(message_or_callback, state: FSMContext):
        try:
            if isinstance(message_or_callback, Message):
                context = await UserService.ensure_user_context(message_or_callback)
                message = message_or_callback
            else:
                context = await UserService.ensure_user_context(message_or_callback)
                message = message_or_callback.message

            if not context:
                await message.answer("Ошибка при загрузке пользователя")
                return

            await QuestionnaireData.reorder_questions()
            questions = await QuestionnaireData.get_questions()

            if not questions:
                await message.answer("В базе данных нет вопросов для анкеты")
                return

            await state.set_state(UserStates.answering_questionnaire)
            await state.update_data(
                current_question_index=0,
                answers={},
                questions=questions,
                db_user_id=context.db_user_id,
                previous_message_id=None,
                chat_id=context.telegram_id
            )

            await QuestionnaireService.show_next_question(message, state)
        except Exception as e:
            logger.error(f"Ошибка при запуске анкеты: {e}")
            await message.answer("Произошла ошибка при запуске анкеты")
            await state.clear()

    @staticmethod
    async def show_next_question(message: Message, state: FSMContext):
        try:
            data = await state.get_data()
            current_index = data['current_question_index']
            questions = data['questions']
            chat_id = data.get('chat_id')

            if not chat_id:
                await message.answer("Ошибка: не удалось определить чат")
                await state.clear()
                return

            previous_message_id = data.get('previous_message_id')
            if previous_message_id:
                await UserService.safe_delete_message(chat_id, previous_message_id)

            if current_index >= len(questions):
                await QuestionnaireService.finish_questionnaire(message, state, data['answers'])
                return

            question = questions[current_index]
            builder = InlineKeyboardBuilder()

            if question['type'] == 'yes_no':
                builder.add(
                    InlineKeyboardButton(text='Да', callback_data=f'answer:yes:{question["id"]}'),
                    InlineKeyboardButton(text='Нет', callback_data=f'answer:no:{question["id"]}')
                )
                if current_index > 0:
                    builder.add(InlineKeyboardButton(text='Прошлый вопрос', callback_data='question:back'))
                builder.adjust(2)

            elif question['type'] == 'rating':
                for i in range(1, 6):
                    builder.add(InlineKeyboardButton(text=str(i), callback_data=f'rating:{i}:{question["id"]}'))
                if current_index > 0:
                    builder.add(InlineKeyboardButton(text='Прошлый вопрос', callback_data='question:back'))
                builder.adjust(5, 1)

            elif question['type'] == 'multiple' and 'options' in question:
                for i, option in enumerate(question['options']):
                    builder.add(InlineKeyboardButton(
                        text=option,
                        callback_data=f'option:{i}:{question["id"]}'
                    ))
                if current_index > 0:
                    builder.add(InlineKeyboardButton(text='Прошлый вопрос', callback_data='question:back'))
                builder.adjust(1)

            sent_message = await bot.send_message(
                chat_id=chat_id,
                text=f"Вопрос {current_index + 1}/{len(questions)}:\n{question['text']}",
                reply_markup=builder.as_markup()
            )

            await state.update_data(previous_message_id=sent_message.message_id)
        except Exception as e:
            logger.error(f"Ошибка при показе вопроса: {e}")
            await message.answer("Произошла ошибка при загрузке вопроса")
            await state.clear()

    @staticmethod
    async def process_answer(callback: CallbackQuery, state: FSMContext):
        try:
            data = await state.get_data()
            answers = data.get('answers', {})
            current_index = data.get('current_question_index', 0)
            questions = data.get('questions', [])
            chat_id = data.get('chat_id')

            if not chat_id:
                await callback.answer("Ошибка сессии", show_alert=True)
                await state.clear()
                return

            callback_parts = callback.data.split(':')
            action_type = callback_parts[0]

            if action_type == 'question' and callback_parts[1] == 'back':
                if current_index > 0:
                    await state.update_data(current_question_index=current_index - 1)
                    await callback.answer()
                    await UserService.safe_delete_message(chat_id, callback.message.message_id)
                    await QuestionnaireService.show_next_question(callback.message, state)
                return

            if action_type == 'answer':
                answer_type = callback_parts[1]
                q_id = int(callback_parts[2])
                answers[q_id] = answer_type == 'yes'

            elif action_type == 'rating':
                rating = int(callback_parts[1])
                q_id = int(callback_parts[2])
                answers[q_id] = rating

            elif action_type == 'option':
                option_idx = int(callback_parts[1])
                q_id = int(callback_parts[2])

                question = None
                for q in questions:
                    if q['id'] == q_id:
                        question = q
                        break

                if question and 'options' in question and option_idx < len(question['options']):
                    answers[q_id] = question['options'][option_idx]

            await state.update_data(answers=answers, current_question_index=current_index + 1)

            await callback.answer()
            await UserService.safe_delete_message(chat_id, callback.message.message_id)
            await QuestionnaireService.show_next_question(callback.message, state)
        except Exception as e:
            logger.error(f"Ошибка при обработке ответа: {e}")
            await callback.answer("Произошла ошибка", show_alert=True)
            await state.clear()

            context = await UserService.ensure_user_context(callback)
            if context:
                await InterfaceService.show_main_menu(context, callback)

    @staticmethod
    async def finish_questionnaire(message: Message, state: FSMContext, answers: dict):
        try:
            data = await state.get_data()
            db_user_id = data.get('db_user_id')
            chat_id = data.get('chat_id')

            previous_message_id = data.get('previous_message_id')
            if previous_message_id and chat_id:
                await UserService.safe_delete_message(chat_id, previous_message_id)

            context = await UserService.get_user_context(chat_id) if chat_id else None
            if not context:
                await message.answer("Ошибка при загрузке пользователя")
                await state.clear()
                return

            context.invalidate_cache()
            await QuestionnaireData.save_answers(db_user_id, answers)

            prediction = await PredictionService.generate_prediction(context, is_from_questionnaire=True)
            await message.answer(f"Спасибо за заполнение анкеты! Ваше предсказание: {prediction}")

            await state.clear()
            await asyncio.sleep(2)
            await InterfaceService.show_main_menu(context, message)
        except Exception as e:
            logger.error(f"Ошибка при завершении анкеты: {e}")
            await message.answer("Произошла ошибка при сохранении результатов")
            await state.clear()


async def init_database():
    """Инициализация базы данных со всеми таблицами и индексами"""
    try:
        async with aiosqlite.connect(Config.DB_NAME) as db:
            await db.execute('''
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    telegram_id BIGINT UNIQUE NOT NULL,
                    username TEXT,
                    first_name TEXT,
                    created_at TEXT NOT NULL,
                    is_admin BOOLEAN DEFAULT 0,
                    is_banned BOOLEAN DEFAULT 0,
                    has_subscription BOOLEAN DEFAULT 1
                )
            ''')

            await db.execute('''
                CREATE TABLE IF NOT EXISTS admins (
                    user_id INTEGER PRIMARY KEY,
                    added_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (user_id) REFERENCES users(id)
                )
            ''')

            await db.execute('''
                CREATE TABLE IF NOT EXISTS profile_questions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    question_text TEXT NOT NULL,
                    order_index INTEGER NOT NULL,
                    question_type TEXT NOT NULL DEFAULT 'yes_no',
                    options TEXT,
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP
                )
            ''')

            await db.execute('''
                CREATE TABLE IF NOT EXISTS profile_answers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    question_id INTEGER NOT NULL,
                    answer_text TEXT NOT NULL,
                    answer_type TEXT NOT NULL,
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (user_id) REFERENCES users(id),
                    FOREIGN KEY (question_id) REFERENCES profile_questions(id),
                    UNIQUE(user_id, question_id)
                )
            ''')

            await db.execute('''
                CREATE TABLE IF NOT EXISTS settings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER UNIQUE NOT NULL,
                    daily_time TEXT DEFAULT '09:00',
                    last_sent_date TEXT,
                    FOREIGN KEY (user_id) REFERENCES users(id)
                )
            ''')

            await db.execute('''
                CREATE TABLE IF NOT EXISTS predictions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    text TEXT NOT NULL,
                    is_personalized BOOLEAN DEFAULT 0,
                    is_daily BOOLEAN DEFAULT 0,
                    user_input TEXT,
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (user_id) REFERENCES users(id)
                )
            ''')

            await db.execute('''
                CREATE TABLE IF NOT EXISTS bans (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    reason TEXT NOT NULL,
                    banned_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (user_id) REFERENCES users(id)
                )
            ''')

            # Создание индексов для оптимизации запросов
            await db.execute('CREATE INDEX IF NOT EXISTS idx_users_telegram ON users(telegram_id)')
            await db.execute('CREATE INDEX IF NOT EXISTS idx_users_banned ON users(is_banned)')
            await db.execute('CREATE INDEX IF NOT EXISTS idx_users_subscription ON users(has_subscription)')
            await db.execute('CREATE INDEX IF NOT EXISTS idx_answers_user ON profile_answers(user_id)')
            await db.execute('CREATE INDEX IF NOT EXISTS idx_predictions_user ON predictions(user_id)')
            await db.execute('CREATE INDEX IF NOT EXISTS idx_settings_time ON settings(daily_time)')

            cursor = await db.execute('SELECT COUNT(*) FROM profile_questions')
            count = (await cursor.fetchone())[0]

            if count == 0:
                default_questions = [
                    (1, 'Вы считаете себя удачливым человеком?', 1, 'yes_no', None),
                    (2, 'Как часто у вас бывает хорошее настроение? (1-5)', 2, 'rating', None),
                    (3, 'Вы верите в предсказания?', 3, 'yes_no', None),
                    (4, 'Как вы относитесь к переменам?', 4, 'multiple', '["Страшусь", "Нейтрально", "Люблю"]'),
                    (5, 'Вы планируете важные дела на ближайшее время?', 5, 'yes_no', None)
                ]

                for q_id, text, order_idx, q_type, options in default_questions:
                    options_json = options
                    await db.execute(
                        '''INSERT OR IGNORE INTO profile_questions 
                           (id, question_text, order_index, question_type, options) 
                           VALUES (?, ?, ?, ?, ?)''',
                        (q_id, text, order_idx, q_type, options_json)
                    )

            await db.commit()
            logger.info("База данных инициализирована")
    except Exception as e:
        logger.error(f"Ошибка при инициализации БД: {e}")
        raise


@dp.message(CommandStart())
async def command_start(message: Message, state: FSMContext):
    """Обработчик команды /start - начало работы с ботом"""
    try:
        context = await UserService.ensure_user_context(message)
        if not context:
            await message.answer("Произошла ошибка при создании пользователя")
            return

        answers = await QuestionnaireData.get_user_answers(context.db_user_id)
        questions = await QuestionnaireData.get_questions()

        has_all_answers = False
        if answers and questions:
            answered_questions = set(answers.keys())
            all_questions = set(q['id'] for q in questions)
            has_all_answers = answered_questions == all_questions

        if not has_all_answers:
            await message.answer("Добро пожаловать! Пройдите небольшую анкету:")
            await QuestionnaireService.start_questionnaire(message, state)
        else:
            await InterfaceService.show_main_menu(context, message)
    except Exception as e:
        logger.error(f"Ошибка в command_start: {e}")
        await message.answer("Произошла ошибка при запуске")


@dp.callback_query(F.data.startswith('menu:'))
async def handle_main_menu(callback: CallbackQuery, state: FSMContext):
    """Обработчик главного меню - перенаправление на нужный раздел"""
    try:
        await callback.answer()
        context = await UserService.ensure_user_context(callback)
        if not context:
            await callback.answer("Ошибка пользователя", show_alert=True)
            return

        if await UserService.check_and_handle_banned(context, callback.message):
            return

        action = callback.data.split(':')[1]
        chat_id = context.telegram_id

        if action == 'prediction':
            prediction = await PredictionService.generate_prediction(context, is_from_questionnaire=True)
            await UserService.safe_delete_message(chat_id, callback.message.message_id)
            await callback.message.answer(f"Ваше предсказание на основе анкеты:\n\n{prediction}")
            await asyncio.sleep(2)
            await InterfaceService.show_main_menu(context, callback)

        elif action == 'personal':
            await state.set_state(UserStates.waiting_for_prediction_input)
            await UserService.safe_delete_message(chat_id, callback.message.message_id)
            await callback.message.answer(
                "Введите, на какую ситуацию вам нужно предсказание (максимум 800 символов):"
            )

        elif action == 'settings':
            await InterfaceService.show_settings_menu(context, callback)

        elif action == 'admin':
            await InterfaceService.show_admin_menu(context, callback)
    except Exception as e:
        logger.error(f"Ошибка в handle_main_menu: {e}")
        await callback.answer("Произошла ошибка", show_alert=True)


@dp.callback_query(F.data.startswith('settings:'))
async def handle_settings(callback: CallbackQuery, state: FSMContext):
    """Обработчик настроек пользователя"""
    try:
        await callback.answer()
        context = await UserService.ensure_user_context(callback)
        if not context:
            await callback.answer("Ошибка пользователя", show_alert=True)
            return

        action = callback.data.split(':')[1]
        chat_id = context.telegram_id

        if action == 'subscribe':
            await UserData.update_subscription(context.db_user_id, True)
            context.invalidate_cache()
            await UserService.safe_delete_message(chat_id, callback.message.message_id)
            await callback.message.answer("Вы подписались на ежедневную рассылку.")
            await asyncio.sleep(1)
            await InterfaceService.show_settings_menu(context, callback)

        elif action == 'unsubscribe':
            await UserData.update_subscription(context.db_user_id, False)
            context.invalidate_cache()
            await UserService.safe_delete_message(chat_id, callback.message.message_id)
            await callback.message.answer("Вы отказались от ежедневной рассылки.")
            await asyncio.sleep(1)
            await InterfaceService.show_settings_menu(context, callback)

        elif action == 'editquestionnaire':
            await UserService.safe_delete_message(chat_id, callback.message.message_id)
            await QuestionnaireService.start_questionnaire(callback, state)

        elif action == 'changetime':
            _, current_time = await UserService.get_user_settings(context)
            await state.set_state(UserStates.selecting_send_time)
            await state.update_data(chat_id=chat_id, current_time=current_time)
            await InterfaceService.show_time_selection_menu(callback, current_time)

        elif action == 'history':
            history = await UserData.get_prediction_history(context.db_user_id, limit=20)

            if not history:
                await callback.answer("История предсказаний пуста", show_alert=True)
                return

            history_text = "История ваших предсказаний:\n\n"
            for i, pred in enumerate(history, 1):
                history_text += f"{i}. {pred['date']} ({pred['type']})\n"
                if pred['user_input']:
                    history_text += f"   Запрос: {pred['user_input'][:50]}...\n"
                history_text += f"   {pred['text'][:100]}...\n\n"

            if len(history_text) > Config.MAX_MESSAGE_LENGTH:
                parts = []
                current_part = ""
                for line in history_text.split('\n\n'):
                    if len(current_part) + len(line) + 2 > Config.MAX_MESSAGE_LENGTH:
                        parts.append(current_part)
                        current_part = line + '\n\n'
                    else:
                        current_part += line + '\n\n'
                if current_part:
                    parts.append(current_part)

                for i, part in enumerate(parts, 1):
                    if i == 1:
                        await callback.message.answer(part)
                    else:
                        await bot.send_message(chat_id=chat_id, text=part)
            else:
                await callback.message.answer(history_text)

            await asyncio.sleep(1)
            await InterfaceService.show_settings_menu(context, callback)

        elif action == 'back':
            await UserService.safe_delete_message(chat_id, callback.message.message_id)
            await InterfaceService.show_main_menu(context, callback)
    except Exception as e:
        logger.error(f"Ошибка в handle_settings: {e}")
        await callback.answer("Произошла ошибка", show_alert=True)


@dp.callback_query(F.data.startswith('time:'))
async def handle_set_time(callback: CallbackQuery, state: FSMContext):
    """Обработчик выбора времени из кнопок"""
    try:
        await callback.answer()
        context = await UserService.ensure_user_context(callback)
        if not context:
            await callback.answer("Ошибка пользователя", show_alert=True)
            return

        selected_time = f"{callback.data.split(':')[1]}:{callback.data.split(':')[2]}"
        success, result_msg = await UserData.update_send_time(context.db_user_id, selected_time)

        if success:
            context.invalidate_cache()
            await callback.message.answer(result_msg)
            await state.clear()
            await asyncio.sleep(1)
            await InterfaceService.show_settings_menu(context, callback)
        else:
            await callback.message.answer(f"Ошибка: {result_msg}")
            await asyncio.sleep(1)
            await InterfaceService.show_settings_menu(context, callback)
    except Exception as e:
        logger.error(f"Ошибка в handle_set_time: {e}")
        await callback.answer("Произошла ошибка")


@dp.message(UserStates.waiting_for_prediction_input)
async def handle_prediction_input(message: Message, state: FSMContext):
    """Обработчик ввода текста для персонализированного предсказания"""
    try:
        context = await UserService.ensure_user_context(message)
        if not context:
            await message.answer("Ошибка пользователя")
            await state.clear()
            return

        user_input = message.text
        prediction = await PredictionService.generate_prediction(context, user_input=user_input)

        await message.answer(f"Ваше персонализированное предсказание:\n\n{prediction}")
        await state.clear()
        await asyncio.sleep(2)
        await InterfaceService.show_main_menu(context, message)
    except Exception as e:
        logger.error(f"Ошибка в handle_prediction_input: {e}")
        await message.answer("Произошла ошибка при обработке запроса")
        await state.clear()


@dp.callback_query(F.data.startswith(('answer:', 'rating:', 'option:', 'question:')))
async def handle_questionnaire_answer(callback: CallbackQuery, state: FSMContext):
    """Обработчик ответов в анкете"""
    try:
        await QuestionnaireService.process_answer(callback, state)
    except Exception as e:
        logger.error(f"Ошибка в handle_questionnaire_answer: {e}")
        await callback.answer("Произошла ошибка", show_alert=True)
        context = await UserService.ensure_user_context(callback)
        if context:
            await InterfaceService.show_main_menu(context, callback)


@dp.callback_query(F.data.startswith('admin:'))
async def handle_admin_panel(callback: CallbackQuery, state: FSMContext):
    """Обработчик админ панели"""
    try:
        await callback.answer()
        context = await UserService.ensure_user_context(callback)
        if not context:
            await callback.answer("Ошибка пользователя", show_alert=True)
            return

        if not await UserService.check_admin_permission(context):
            await callback.message.answer("У вас нет прав администратора")
            return

        action = callback.data.split(':')[1]
        chat_id = context.telegram_id

        if action == 'users':
            users = await AdminData.get_all_users()
            if not users:
                await callback.message.answer("В базе данных нет пользователей")
                return

            user_list = []
            for user in users:
                status = "Забанен" if user['is_banned'] else "Активен"
                subscription = "Подписка активна" if user['has_subscription'] else "Без подписки"

                user_list.append(
                    f"ID: {user['telegram_id']}\n"
                    f"Юзернейм: {user['username']}\n"
                    f"Дата регистрации: {user['created_at']}\n"
                    f"Статус: {status}\n"
                    f"Подписка: {subscription}\n"
                    f"Время отправки: {user['daily_time']}\n"
                    f"Предсказаний: {user['predictions_count']}\n"
                    f"Ответов анкеты: {user['answers_count']}\n"
                    f"{'-' * 30}"
                )

            message_text = "Список пользователей:\n\n" + "\n".join(user_list)
            if len(message_text) > Config.MAX_MESSAGE_LENGTH:
                parts = [message_text[i:i + Config.MAX_MESSAGE_LENGTH] for i in
                         range(0, len(message_text), Config.MAX_MESSAGE_LENGTH)]
                for part in parts:
                    await callback.message.answer(part)
            else:
                await callback.message.answer(message_text)

            await asyncio.sleep(1)
            await InterfaceService.show_admin_menu(context, callback)

        elif action == 'questions':
            questions = await QuestionnaireData.get_questions()
            if not questions:
                await callback.message.answer("В базе данных нет вопросов для анкеты")
                return

            builder = InlineKeyboardBuilder()
            for question in questions:
                builder.add(InlineKeyboardButton(
                    text=f"Вопрос {question['order_index']}: {question['text'][:30]}...",
                    callback_data=f'edit_question:{question["id"]}'
                ))
            builder.add(InlineKeyboardButton(text='Добавить вопрос', callback_data='admin_add_question'))
            builder.add(InlineKeyboardButton(text='Назад', callback_data='admin:back'))
            builder.adjust(1)

            await UserService.safe_delete_message(chat_id, callback.message.message_id)
            await callback.message.answer(
                "Выберите вопрос для редактирования или добавьте новый:",
                reply_markup=builder.as_markup()
            )

        elif action == 'ban':
            await state.set_state(UserStates.waiting_for_user_id_to_ban)
            await UserService.safe_delete_message(chat_id, callback.message.message_id)
            await callback.message.answer("Введите Telegram ID пользователя, которого нужно забанить:")

        elif action == 'commands':
            admin_commands = """
Доступные команды администратора:

/init_admin - Инициализировать первого администратора (использовать один раз)
/add_admin <telegram_id> - Добавить нового администратора
/remove_admin <telegram_id> - Удалить администратора
/admin_list - Показать список администраторов

Примеры:
/add_admin 123456789
/remove_admin 987654321
"""

            await UserService.safe_delete_message(chat_id, callback.message.message_id)
            await callback.message.answer(admin_commands)
            await asyncio.sleep(2)
            await InterfaceService.show_admin_menu(context, callback)

        elif action == 'back':
            await UserService.safe_delete_message(chat_id, callback.message.message_id)
            await InterfaceService.show_main_menu(context, callback)
    except Exception as e:
        logger.error(f"Ошибка в handle_admin_panel: {e}")
        await callback.answer("Произошла ошибка", show_alert=True)


# Обработчики админских функций для вопросов анкеты
@dp.callback_query(F.data.startswith('edit_question:'))
async def handle_edit_question_menu(callback: CallbackQuery, state: FSMContext):
    try:
        await callback.answer()
        context = await UserService.ensure_user_context(callback)
        if not context or not await UserService.check_admin_permission(context):
            return

        question_id = int(callback.data.split(':')[1])
        question = await QuestionnaireData.get_question_by_id(question_id)
        if not question:
            return

        builder = InlineKeyboardBuilder()
        builder.add(
            InlineKeyboardButton(text='Изменить текст', callback_data=f'change_text:{question_id}'),
            InlineKeyboardButton(text='Изменить тип вопроса', callback_data=f'change_type:{question_id}'),
            InlineKeyboardButton(text='Изменить варианты ответов', callback_data=f'change_options:{question_id}'),
            InlineKeyboardButton(text='Удалить вопрос', callback_data=f'delete_question:{question_id}'),
            InlineKeyboardButton(text='Назад', callback_data='admin:questions')
        )
        builder.adjust(1)

        await UserService.safe_delete_message(context.telegram_id, callback.message.message_id)
        await callback.message.answer(
            f"Вопрос #{question['order_index']}: {question['text']}\n"
            f"Тип: {question['type']}\n"
            f"Выберите действие:",
            reply_markup=builder.as_markup()
        )
    except Exception as e:
        logger.error(f"Ошибка в handle_edit_question_menu: {e}")
        await callback.answer("Произошла ошибка", show_alert=True)


@dp.callback_query(F.data == 'admin_add_question')
async def handle_admin_add_question(callback: CallbackQuery, state: FSMContext):
    try:
        await callback.answer()
        context = await UserService.ensure_user_context(callback)
        if not context or not await UserService.check_admin_permission(context):
            return

        await state.update_data(previous_message_id=callback.message.message_id)
        await UserService.safe_delete_message(context.telegram_id, callback.message.message_id)
        await callback.message.answer(
            "Введите текст нового вопроса (максимум 500 символов):"
        )
    except Exception as e:
        logger.error(f"Ошибка в handle_admin_add_question: {e}")
        await callback.answer("Произошла ошибка", show_alert=True)


# Обработчики для бана пользователей
@dp.message(UserStates.waiting_for_user_id_to_ban)
async def handle_user_id_for_ban(message: Message, state: FSMContext):
    try:
        context = await UserService.ensure_user_context(message)
        if not context or not await UserService.check_admin_permission(context):
            await message.answer("У вас нет прав администратора")
            await state.clear()
            return

        telegram_id_str = message.text.strip()
        is_valid, telegram_id = ValidationService.validate_user_id(telegram_id_str)
        if not is_valid:
            await message.answer("Неверный формат ID. Введите числовой Telegram ID:")
            return

        if telegram_id == context.telegram_id:
            await message.answer("Вы не можете забанить самого себя!")
            await state.clear()
            await InterfaceService.show_admin_menu(context, message)
            return

        await state.update_data(ban_user_telegram_id=telegram_id)
        await state.set_state(UserStates.waiting_for_ban_reason)
        await message.answer("Введите причину бана:")
    except Exception as e:
        logger.error(f"Ошибка в handle_user_id_for_ban: {e}")
        await message.answer("Произошла ошибка")
        await state.clear()


@dp.message(UserStates.waiting_for_ban_reason)
async def handle_ban_reason(message: Message, state: FSMContext):
    try:
        context = await UserService.ensure_user_context(message)
        if not context or not await UserService.check_admin_permission(context):
            await message.answer("У вас нет прав администратора")
            await state.clear()
            return

        reason = message.text.strip()
        if not reason:
            await message.answer("Причина не может быть пустой. Введите причину бана:")
            return

        data = await state.get_data()
        telegram_id = data.get('ban_user_telegram_id')
        if not telegram_id:
            await message.answer("Ошибка: не найден ID пользователя")
            await state.clear()
            return

        async with aiosqlite.connect(Config.DB_NAME) as db:
            cursor = await db.execute('SELECT id FROM users WHERE telegram_id = ?', (telegram_id,))
            result = await cursor.fetchone()
            if not result:
                await message.answer(f"Пользователь с ID {telegram_id} не найден")
                await state.clear()
                await InterfaceService.show_admin_menu(context, message)
                return

            await AdminData.ban_user(result[0], reason)

        await message.answer(f"Пользователь {telegram_id} успешно забанен. Причина: {reason}")
        await state.clear()
        await asyncio.sleep(1)
        await InterfaceService.show_admin_menu(context, message)
    except Exception as e:
        logger.error(f"Ошибка в handle_ban_reason: {e}")
        await message.answer("Произошла ошибка при бане пользователя")
        await state.clear()


# Админские команды
@dp.message(Command('init_admin'))
async def handle_init_admin(message: Message):
    try:
        context = await UserService.ensure_user_context(message)
        if not context:
            await message.answer("Ошибка при загрузке пользователя")
            return

        async with aiosqlite.connect(Config.DB_NAME) as db:
            cursor = await db.execute('SELECT COUNT(*) FROM admins')
            count = (await cursor.fetchone())[0]
            if count > 0:
                await message.answer("В системе уже есть администраторы.")
                return

        await AdminData.add_admin(context.db_user_id)
        await message.answer("Вы добавлены как первый администратор системы!")
        await InterfaceService.show_main_menu(context, message)
    except Exception as e:
        logger.error(f"Ошибка в handle_init_admin: {e}")
        await message.answer("Произошла ошибка при инициализации администратора")


@dp.message(Command('add_admin'))
async def handle_add_admin(message: Message):
    try:
        context = await UserService.ensure_user_context(message)
        if not context or not await UserService.check_admin_permission(context):
            await message.answer("У вас нет прав для выполнения этой команды!")
            return

        parts = message.text.split()
        if len(parts) != 2:
            await message.answer("Использование: /add_admin <telegram_id>")
            return

        telegram_id_str = parts[1]
        if not telegram_id_str.isdigit():
            await message.answer("Telegram ID должен быть числом")
            return

        new_admin_telegram_id = int(telegram_id_str)

        async with aiosqlite.connect(Config.DB_NAME) as db:
            cursor = await db.execute('SELECT id FROM users WHERE telegram_id = ?', (new_admin_telegram_id,))
            result = await cursor.fetchone()
            if not result:
                await message.answer(f"Пользователь с ID {new_admin_telegram_id} не найден")
                return

            await AdminData.add_admin(result[0])

        await message.answer(f"Пользователь {new_admin_telegram_id} добавлен как администратор")
    except Exception as e:
        logger.error(f"Ошибка в handle_add_admin: {e}")
        await message.answer("Произошла ошибка при добавлении администратора")


@dp.message(Command('remove_admin'))
async def handle_remove_admin(message: Message):
    try:
        context = await UserService.ensure_user_context(message)
        if not context or not await UserService.check_admin_permission(context):
            await message.answer("У вас нет прав для выполнения этой команды!")
            return

        parts = message.text.split()
        if len(parts) != 2:
            await message.answer("Использование: /remove_admin <telegram_id>")
            return

        telegram_id_str = parts[1]
        if not telegram_id_str.isdigit():
            await message.answer("Telegram ID должен быть числом")
            return

        admin_to_remove_telegram_id = int(telegram_id_str)

        async with aiosqlite.connect(Config.DB_NAME) as db:
            cursor = await db.execute('SELECT id FROM users WHERE telegram_id = ?', (admin_to_remove_telegram_id,))
            result = await cursor.fetchone()
            if not result:
                await message.answer(f"Пользователь с ID {admin_to_remove_telegram_id} не найден")
                return

            await AdminData.remove_admin(result[0])

        await message.answer(f"Пользователь {admin_to_remove_telegram_id} удален из администраторов")
    except Exception as e:
        logger.error(f"Ошибка в handle_remove_admin: {e}")
        await message.answer("Произошла ошибка при удалении администратора")


@dp.message(Command('admin_list'))
async def handle_admin_list(message: Message):
    try:
        context = await UserService.ensure_user_context(message)
        if not context or not await UserService.check_admin_permission(context):
            await message.answer("У вас нет прав для выполнения этой команды!")
            return

        async with aiosqlite.connect(Config.DB_NAME) as db:
            cursor = await db.execute(
                '''SELECT u.telegram_id, u.username, u.first_name, a.added_at
                   FROM admins a JOIN users u ON a.user_id = u.id
                   ORDER BY a.added_at'''
            )
            admins = await cursor.fetchall()

            if not admins:
                await message.answer("В системе нет администраторов")
                return

            admin_list = []
            for i, (telegram_id, username, first_name, added_at) in enumerate(admins, 1):
                admin_list.append(
                    f"{i}. ID: {telegram_id}\n"
                    f"   Имя: {first_name or 'Не указано'}\n"
                    f"   Юзернейм: @{username or 'Не указан'}\n"
                    f"   Добавлен: {added_at[:10] if added_at else 'Неизвестно'}"
                )

            await message.answer("Список администраторов:\n\n" + "\n\n".join(admin_list))
    except Exception as e:
        logger.error(f"Ошибка в handle_admin_list: {e}")
        await message.answer("Произошла ошибка при получении списка администраторов")


async def send_scheduled_messages(hour: int, minute: int = 0):
    """Отправка запланированных сообщений в указанный час и минуту"""
    try:
        logger.info(f"Отправка ежедневных предсказаний в {hour:02d}:{minute:02d}")
        users_with_answers = await SchedulerData.get_users_for_sending(hour, minute)

        if not users_with_answers:
            return

        success_count = 0
        for user_data in users_with_answers:
            try:
                context = await UserService.get_user_context(user_data['telegram_id'])
                if not context:
                    continue

                prediction = await PredictionService.generate_prediction(context, is_daily=True)

                await bot.send_message(
                    chat_id=context.telegram_id,
                    text=f"Ваше ежедневное предсказание на основе анкеты:\n\n{prediction}\n\n"
                         f"Следующее предсказание завтра в {user_data['daily_time']}"
                )
                success_count += 1
                await asyncio.sleep(0.1)

            except TelegramForbiddenError:
                logger.warning(f"Пользователь {user_data['telegram_id']} заблокировал бота")
            except TelegramRetryAfter as e:
                await asyncio.sleep(e.retry_after)
            except Exception as e:
                logger.error(f"Ошибка отправки пользователю {user_data['telegram_id']}: {e}")

        logger.info(f"Отправка в {hour:02d}:{minute:02d} завершена: успешно {success_count}")
    except Exception as e:
        logger.error(f"Ошибка в send_scheduled_messages: {e}")


async def scheduler():
    """Планировщик рассылки для разных часов и минут"""
    logger.info(f"Планировщик запущен")

    while True:
        try:
            now = datetime.now()
            current_hour = now.hour
            current_minute = now.minute

            if current_hour in Config.SENDING_HOURS:
                for minute in Config.SENDING_MINUTES:
                    if current_minute == minute:
                        await asyncio.sleep(1)
                        await send_scheduled_messages(current_hour, minute)
                        await asyncio.sleep(55)
                        break

            next_times = []
            for hour in Config.SENDING_HOURS:
                for minute in Config.SENDING_MINUTES:
                    next_time = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
                    if next_time < now:
                        next_time += timedelta(days=1)
                    next_times.append(next_time)

            if next_times:
                next_time = min(next_times)
                wait_seconds = (next_time - now).total_seconds()

                if wait_seconds > 0:
                    await asyncio.sleep(wait_seconds)
                else:
                    await asyncio.sleep(30)
            else:
                await asyncio.sleep(60)

        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"Ошибка в планировщике: {e}")
            await asyncio.sleep(60)


async def main():
    """Основная функция запуска бота"""
    try:
        await init_database()
        logger.info("Бот запущен и готов к работе")

        scheduler_task = asyncio.create_task(scheduler())
        await dp.start_polling(bot)

    except KeyboardInterrupt:
        logger.info("Бот остановлен пользователем")
    except Exception as e:
        logger.error(f"Критическая ошибка в main: {e}")
    finally:
        if 'scheduler_task' in locals():
            scheduler_task.cancel()
            try:
                await scheduler_task
            except asyncio.CancelledError:
                pass
        await bot.session.close()


if __name__ == '__main__':
    asyncio.run(main())