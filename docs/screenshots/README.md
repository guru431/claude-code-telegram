# Claude Code Telegram · Screenshots / Скриншоты

[English overview](../../README.md) · [Русское описание](../../README.ru.md)

These screenshots show one fictional book catalog project and its related repositories. Click a screen name to view the full PNG.

На снимках показан вымышленный каталог книг и связанные с ним репозитории. Нажмите на название экрана, чтобы открыть PNG в полном размере.

| Screen / Экран | What to try | Что попробовать |
| --- | --- | --- |
| [Coding session](coding.png) · [Задача на русском](coding-ru.png) | Select `/repo bookshop`, switch to `/agent codex` and ask the agent to fix a repeated book on the second page. | Выберите `/repo bookshop`, переключитесь на `/agent codex` и попросите убрать повтор книги на второй странице. |
| [Projects / Проекты](projects.png) | Open `/repo` to see folders, Git repositories and the current selection. | Отправьте `/repo`, чтобы увидеть папки, Git-репозитории и текущий выбор. |
| [Sessions / Сессии](sessions.png) | Open `/sessions` and pick a conversation by its first and latest prompts. | В `/sessions` найдите диалог по первому и последнему запросам. |
| [Question / Вопрос](question.png) | Choose a file format for an export or reply with your own answer. | Выберите формат экспорта кнопкой или пришлите свой вариант в ответном сообщении. |
| [Usage / Расходы](usage.png) | Use `/cost` to compare spending over 7 and 30 days and check today's Codex token count. | В `/cost` сравните расходы за 7 и 30 дней и проверьте, сколько токенов Codex уже потрачено. |
| [Progress / Ход работы](progress-mobile.png) | Set `/verbose 2` and ask for a test. Watch the file edits and test command. | Включите `/verbose 2` и попросите добавить тест. Бот покажет изменения файлов и команду запуска. |
| [Voice / Голосовое сообщение](voice-mobile.png) | Enable `VOICE_REVIEW_TRANSCRIPTION=true` with a configured voice provider. Review the transcript before sending it to the agent. | Настройте распознавание речи и включите `VOICE_REVIEW_TRANSCRIPTION=true`. Проверьте текст перед отправкой агенту. |

## How we captured the screens / Как сделаны снимки

We loaded the chat view from [Telegram Web A](https://github.com/Ajaxy/telegram-tt/tree/37a8b9bbb9e62ca712076eb5a40799ebfd5405e9) in an isolated Chromium profile with external requests blocked. The bot's [command handlers](../../src/bot/orchestrator.py) produced the messages and buttons. The [response formatter](../../src/bot/utils/formatting.py) converted sample agent replies to Telegram HTML. Projects, prompts, model output, test results, audio metadata and usage figures are fictional. No account, live bot or model was connected.

Для съёмки мы открыли окно чата Telegram Web A в отдельном профиле Chromium и заблокировали внешние запросы. Тексты командных ответов и кнопки сформировали [обработчики бота](../../src/bot/orchestrator.py). Примеры ответов агента прошли через [форматирование для Telegram](../../src/bot/utils/formatting.py). Проекты, переписка, результаты тестов, данные голосового сообщения и расходы вымышлены. Аккаунт Telegram, работающий бот и модели не подключались.

| View / Вид | Viewport / Окно | PNG |
| --- | --- | --- |
| Coding / Работа с кодом | 864 × 702 | 1728 × 1404 |
| Projects and sessions / Проекты и сессии | 490 × 590 | 980 × 1180 |
| Question and usage / Вопрос и расходы | 540 × 584 | 1080 × 1168 |
| Mobile / На телефоне | 390 × 712 | 780 × 1424 |

Dark theme, English client, 2× pixel density. The Russian example keeps the bot's original English command replies.

Тёмная тема, английский интерфейс клиента, плотность пикселей 2×. В русском примере сохранены исходные английские ответы бота на команды.
