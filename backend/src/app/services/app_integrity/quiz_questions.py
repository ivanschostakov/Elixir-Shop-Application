from typing import Literal

QuizLanguage = Literal["ru", "en", "kz"]

# Keep matching options in the same order in each language. The first is correct.
QUIZ_QUESTIONS: dict[QuizLanguage, tuple[tuple[str, tuple[str, ...]], ...]] = {
    "ru": (
        ("Какого цвета небо днём?", ("Голубое", "Зелёное", "Красное", "Чёрное")),
        ("Какой звук издаёт кошка?", ("Мяу", "Гав", "Му", "Пи-пи")),
        ("Где живут рыбы?", ("В воде", "В небе", "В шкафу", "На дереве")),
        ("Сколько лап у кошки?", ("4", "2", "3", "6")),
        ("Что надевают на ноги?", ("Обувь", "Шапку", "Перчатки", "Очки")),
        ("Что из этого обычно пьют?", ("Воду", "Камень", "Подушку", "Ложку")),
        ("Чем человек слышит?", ("Ушами", "Глазами", "Ногами", "Руками")),
        ("Где растут яблоки?", ("На дереве", "Под водой", "В небе", "На камне")),
    ),
    "en": (
        ("What color is the sky on a clear day?", ("Blue", "Green", "Red", "Black")),
        ("What sound does a cat make?", ("Meow", "Woof", "Moo", "Beep")),
        ("Where do fish live?", ("In water", "In the sky", "In a cupboard", "In a tree")),
        ("How many paws does a cat have?", ("4", "2", "3", "6")),
        ("What do you wear on your feet?", ("Shoes", "A hat", "Gloves", "Glasses")),
        ("Which of these do people normally drink?", ("Water", "A stone", "A pillow", "A spoon")),
        ("Which body part do you use to hear?", ("Ears", "Eyes", "Legs", "Hands")),
        ("Where do apples grow?", ("On a tree", "Underwater", "In the sky", "On a rock")),
    ),
    "kz": (
        ("Ашық күнде аспанның түсі қандай?", ("Көгілдір", "Жасыл", "Қызыл", "Қара")),
        ("Мысық қандай дыбыс шығарады?", ("Мияу", "Ау-ау", "Мө-ө", "Пи-пи")),
        ("Балықтар қайда тіршілік етеді?", ("Суда", "Аспанда", "Шкафта", "Ағашта")),
        ("Мысықтың неше аяғы бар?", ("4", "2", "3", "6")),
        ("Аяққа не киеді?", ("Аяқкиім", "Баскиім", "Қолғап", "Көзілдірік")),
        ("Осылардың қайсысын ішеді?", ("Су", "Тас", "Жастық", "Қасық")),
        ("Адам немен естиді?", ("Құлақпен", "Көзбен", "Аяқпен", "Қолмен")),
        ("Алма қайда өседі?", ("Ағашта", "Су астында", "Аспанда", "Таста")),
    ),
}
