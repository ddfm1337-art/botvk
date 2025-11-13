import sqlite3
import os
import time
import threading
from datetime import datetime, timedelta
from dotenv import load_dotenv
import vk_api
from vk_api.bot_longpoll import VkBotLongPoll, VkBotEventType
from vk_api.utils import get_random_id
from google.genai import Client

load_dotenv()

# Настройки
VK_GROUP_TOKEN = os.getenv("VK_GROUP_TOKEN")
VK_GROUP_ID = os.getenv("VK_GROUP_ID")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
ADMIN_VK_ID = int(os.getenv("ADMIN_VK_ID", "0"))

print("🚀 Запуск бота...")

# Инициализация VK
vk_session = vk_api.VkApi(token=VK_GROUP_TOKEN)
vk = vk_session.get_api()
longpoll = VkBotLongPoll(vk_session, VK_GROUP_ID)

# Инициализация Gemini
try:
    gemini_client = Client(api_key=GEMINI_API_KEY)
    print("✅ Gemini подключен")
except Exception as e:
    print(f"❌ Ошибка Gemini: {e}")
    gemini_client = None

# Система тарифов (запросы : цена)
TARIFFS = {
    10: 50,
    25: 70, 
    50: 149,
    100: 270
}

# Глобальная очередь
requests_queue = []
last_request_time = 0
processing = False

def send_message(user_id, message):
    """Функция отправки сообщений"""
    try:
        result = vk.messages.send(
            user_id=user_id,
            message=message,
            random_id=get_random_id()
        )
        print(f"📤 Отправлено: {user_id}")
        return True
    except Exception as e:
        print(f"❌ Ошибка отправки: {e}")
        return False

def init_db():
    """Инициализация базы данных с обновлением структуры"""
    conn = sqlite3.connect("users.db", check_same_thread=False)
    cursor = conn.cursor()

    # Создаем основную таблицу пользователей
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS users (
        user_id INTEGER PRIMARY KEY,
        username TEXT,
        requests_available INTEGER DEFAULT 5,
        total_requests_used INTEGER DEFAULT 0,
        last_reset_date TEXT
    )
    ''')

    # Удаляем старую таблицу payments если есть и создаем новую
    cursor.execute('DROP TABLE IF EXISTS payments')

    # Создаем новую таблицу платежей с правильными колонками
    cursor.execute('''
    CREATE TABLE payments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER,
        tariff INTEGER,
        amount INTEGER,
        status TEXT DEFAULT 'completed',
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP
    )
    ''')

    conn.commit()
    print("✅ База данных создана/обновлена")
    return conn, cursor

# Инициализация БД
conn, cursor = init_db()

def get_user_balance(user_id):
    """Получить баланс пользователя"""
    cursor.execute(
        "SELECT requests_available, last_reset_date FROM users WHERE user_id = ?", 
        (user_id,)
    )
    result = cursor.fetchone()

    if not result:
        # Новый пользователь - 5 бесплатных запросов
        today = datetime.now().date().isoformat()
        cursor.execute(
            "INSERT INTO users (user_id, username, requests_available, last_reset_date) VALUES (?, ?, 5, ?)",
            (user_id, f"id{user_id}", today)
        )
        conn.commit()
        return 5, datetime.now().date()

    requests_available, last_reset_date_str = result

    # Обрабатываем дату
    if last_reset_date_str:
        try:
            last_reset_date = datetime.strptime(last_reset_date_str, '%Y-%m-%d').date()
        except:
            last_reset_date = datetime.now().date()
    else:
        last_reset_date = datetime.now().date()

    today = datetime.now().date()

    # Проверяем ежедневное пополнение +1 запрос
    if last_reset_date < today:
        # Добавляем +1 запрос и обновляем дату
        new_balance = requests_available + 1
        today_str = today.isoformat()
        cursor.execute(
            "UPDATE users SET requests_available = ?, last_reset_date = ? WHERE user_id = ?",
            (new_balance, today_str, user_id)
        )
        conn.commit()
        return new_balance, today

    return requests_available, last_reset_date

def use_request(user_id):
    """Использовать один запрос"""
    balance, last_reset = get_user_balance(user_id)

    if balance > 0:
        cursor.execute(
            "UPDATE users SET requests_available = requests_available - 1, total_requests_used = total_requests_used + 1 WHERE user_id = ?",
            (user_id,)
        )
        conn.commit()
        return True
    return False

def add_requests(user_id, count):
    """Добавить запросы пользователю"""
    try:
        # Получаем текущий баланс
        balance, _ = get_user_balance(user_id)
        new_balance = balance + count

        print(f"💰 Текущий баланс: {balance}, добавляем: {count}, новый баланс: {new_balance}")

        # Обновляем баланс
        cursor.execute(
            "UPDATE users SET requests_available = ? WHERE user_id = ?",
            (new_balance, user_id)
        )
        conn.commit()

        # Записываем платеж
        tariff_amount = TARIFFS.get(count, 0)
        print(f"💳 Записываем платеж: тариф {count}, сумма {tariff_amount}")

        cursor.execute(
            "INSERT INTO payments (user_id, tariff, amount, status) VALUES (?, ?, ?, 'completed')",
            (user_id, count, tariff_amount)
        )
        conn.commit()

        print(f"✅ Успешно добавлено {count} запросов пользователю {user_id}")
        return new_balance

    except Exception as e:
        print(f"❌ Ошибка в add_requests: {e}")
        raise e

def ask_gemini(question):
    """Запрос к Gemini"""
    if not gemini_client:
        return "🤖 Сервис временно недоступен"

    try:
        prompt = """Ты — «Учёный Ботик», добрый и умный репетитор для школьников. 
Отвечай на русском, помогай с учебой, будь дружелюбным.

Вопрос: """ + question

        response = gemini_client.models.generate_content(
            model="gemini-2.0-flash", 
            contents=prompt
        )

        return response.text.strip()

    except Exception as e:
        print(f"❌ Ошибка Gemini: {e}")
        return "🤖 Ошибка при обработке запроса"

def process_requests():
    """Обработка очереди запросов"""
    global last_request_time, processing

    print("🔄 Обработчик очереди запущен")

    while True:
        try:
            if requests_queue and not processing:
                processing = True

                user_id, text, username = requests_queue[0]
                print(f"🎯 Обрабатываю запрос от {username}: {text}")

                # Проверяем время между запросами
                current_time = time.time()
                time_since_last = current_time - last_request_time

                if time_since_last < 30:
                    wait_time = 30 - time_since_last
                    print(f"⏳ Ждем {wait_time:.1f} секунд...")
                    time.sleep(wait_time)

                last_request_time = time.time()

                # Получаем ответ от Gemini
                answer = ask_gemini(text)
                print(f"🤖 Получен ответ: {answer[:100]}...")

                # Отправляем ответ
                send_message(user_id, answer)
                print(f"✅ Ответ отправлен {username}")

                # Удаляем из очереди
                requests_queue.pop(0)
                print(f"📊 Очередь: {len(requests_queue)} запросов")

            else:
                time.sleep(1)

        except Exception as e:
            print(f"💥 Ошибка в обработчике: {e}")
            time.sleep(5)
        finally:
            processing = False

def handle_admin_command(user_id, text, username):
    """Обработка команд администратора"""
    if user_id != ADMIN_VK_ID:
        send_message(user_id, "❌ У вас нет прав для этой команды")
        return

    parts = text.split()
    command = parts[1] if len(parts) > 1 else ""

    if command == "статистика":
        # Статистика бота
        total_users = cursor.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        total_requests = cursor.execute("SELECT SUM(total_requests_used) FROM users").fetchone()[0] or 0
        total_payments = cursor.execute("SELECT SUM(amount) FROM payments WHERE status = 'completed'").fetchone()[0] or 0

        stats = f"""📊 СТАТИСТИКА БОТА:

👥 Пользователей: {total_users}
📨 Всего запросов: {total_requests}
💰 Выручка: {total_payments}₽
📋 Очередь: {len(requests_queue)}"""

        send_message(user_id, stats)

    elif command == "баланс" and len(parts) > 2:
        # Проверить баланс пользователя
        try:
            target_id = int(parts[2])
            balance, last_reset = get_user_balance(target_id)

            cursor.execute("SELECT username FROM users WHERE user_id = ?", (target_id,))
            target_user = cursor.fetchone()
            target_username = target_user[0] if target_user else "неизвестный"

            send_message(user_id, f"💰 Баланс {target_username}: {balance} запросов")
        except Exception as e:
            print(f"❌ Ошибка в команде баланс: {e}")
            send_message(user_id, "❌ Ошибка: неверный ID пользователя")

    elif command == "добавить" and len(parts) > 3:
        # Добавить запросы пользователю
        try:
            target_id = int(parts[2])
            count = int(parts[3])

            print(f"🛠️ Админ пытается добавить {count} запросов пользователю {target_id}")

            if count in TARIFFS:
                new_balance = add_requests(target_id, count)

                cursor.execute("SELECT username FROM users WHERE user_id = ?", (target_id,))
                target_user = cursor.fetchone()
                target_username = target_user[0] if target_user else "неизвестный"

                send_message(user_id, f"✅ Добавлено {count} запросов пользователю {target_username}. Новый баланс: {new_balance}")

                # Уведомляем пользователя
                send_message(target_id, f"🎉 Вам добавлено {count} запросов! Теперь у вас {new_balance} запросов.")
            else:
                send_message(user_id, "❌ Неверный тариф. Доступные: 10, 25, 50, 100")

        except Exception as e:
            print(f"❌ Ошибка в команде добавить: {e}")
            send_message(user_id, f"❌ Ошибка при добавлении запросов: {e}")

    elif command == "помощь":
        help_text = """🛠️ КОМАНДЫ АДМИНА:

• админ статистика - общая статистика
• админ баланс [id] - баланс пользователя  
• админ добавить [id] [кол-во] - добавить запросы
• админ помощь - эта справка

Тарифы: 10(50₽), 25(70₽), 50(149₽), 100(270₽)"""
        send_message(user_id, help_text)

    else:
        send_message(user_id, "❌ Неизвестная команда. Напиши 'админ помощь'")

# Запускаем обработчик очереди
print("🔄 Запускаю обработчик очереди...")
processing_thread = threading.Thread(target=process_requests, daemon=True)
processing_thread.start()

print("✅ Бот готов к работе!")

# Главный цикл
while True:
    try:
        for event in longpoll.listen():
            if event.type == VkBotEventType.MESSAGE_NEW:
                msg = event.object.message
                user_id = msg['from_id']
                text = msg['text'].strip()

                # Получаем username
                try:
                    user_info = vk.users.get(user_ids=user_id, fields='screen_name')[0]
                    username = user_info.get('screen_name', f"id{user_id}")
                except:
                    username = f"id{user_id}"

                # Обновляем username в БД
                cursor.execute(
                    "INSERT OR REPLACE INTO users (user_id, username) VALUES (?, ?)",
                    (user_id, username)
                )
                conn.commit()

                print(f"💬 Сообщение от {username}: {text}")

                # Команды администратора
                if text.lower().startswith('админ'):
                    handle_admin_command(user_id, text, username)
                    continue

                # Обработка команд пользователя
                if text.lower() in ['start', 'начать']:
                    balance, last_reset = get_user_balance(user_id)
                    welcome = f"""👋 Привет! Я Учёный Ботик 🤖

🎯 Система запросов:
• Бесплатно: {balance} запросов доступно
• Ежедневно: +1 бесплатный запрос
• Платно: докупи дополнительные запросы

💎 ТАРИФЫ:
10 запросов - 50₽
25 запросов - 70₽  
50 запросов - 149₽
100 запросов - 270₽

💳 ДЛЯ ПОКУПКИ:
1. Переведите сумму на номер: 8 962 678 82 76
2. В КОММЕНТАРИИ укажите: ЗАПРОСЫ и VK ID {user_id}
3. Пришлите скриншот перевода в ответ на это сообщение

Запросы будут добавлены в течение 5 минут! ⚡

Просто задай вопрос! ✅"""
                    send_message(user_id, welcome)

                elif text.lower() in ['баланс', 'balance']:
                    balance, last_reset = get_user_balance(user_id)
                    send_message(user_id, f"💰 Ваш баланс: {balance} запросов")

                elif text.lower() in ['тарифы', 'tariffs']:
                    tariffs_text = f"""💎 ТАРИФЫ НА ЗАПРОСЫ:

10 запросов - 50₽
25 запросов - 70₽
50 запросов - 149₽  
100 запросов - 270₽

💳 ДЛЯ ПОКУПКИ:
Переведите сумму на 8 962 678 82 76
В комментарии: ЗАПРОСЫ и VK ID {user_id}
Пришлите скриншот чека

Ваш VK ID для комментария: {user_id}"""
                    send_message(user_id, tariffs_text)

                elif text.lower() in ['id', 'мой id', 'мойид']:
                    send_message(user_id, f"🆔 Ваш VK ID: {user_id}\n\nЭтот номер нужен для комментария при переводе!")

                elif text.lower() in ['помощь', 'help']:
                    help_text = f"""📋 КОМАНДЫ:

• start - информация о боте
• баланс - проверить баланс
• тарифы - посмотреть тарифы
• id - узнать свой VK ID
• помощь - эта справка

💳 ДЛЯ ПОКУПКИ ЗАПРОСОВ:
Переведите на 8 962 678 82 76
В комментарии: ЗАПРОСЫ и VK ID {user_id}

Задавайте вопросы! 📚"""
                    send_message(user_id, help_text)

                else:
                    # Проверяем баланс
                    balance, last_reset = get_user_balance(user_id)

                    if balance <= 0:
                        send_message(user_id, f"""❌ Запросы закончились! Баланс: 0

💎 Приобретите дополнительные запросы!
Напишите 'тарифы' для просмотра тарифов

Ваш VK ID для перевода: {user_id}""")
                        continue

                    # Используем запрос
                    if use_request(user_id):
                        queue_size = len(requests_queue)
                        send_message(user_id, f"📥 Запрос в очереди ({queue_size + 1}). Баланс: {balance-1} запросов. Ждите... ⏳")
                        requests_queue.append((user_id, text, username))
                        print(f"✅ Запрос добавлен в очередь. Всего в очереди: {len(requests_queue)}")
                    else:
                        send_message(user_id, "❌ Ошибка списания запроса")

    except Exception as e:
        print(f"💥 Ошибка: {e}")
        time.sleep(5)