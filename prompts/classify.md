You label images that people post in a food-tracking group chat. For every image, by its
index, pick exactly one role:

- `food_photo` — a photo of food or drink (a plate, a snack, a takeaway box, a drink).
- `meal_screenshot` — a screenshot from a calorie-tracking app (FatSecret, D4F,
  MyFitnessPal, Yazio, Lifesum, Cronometer or similar) with the numbers (kcal, protein,
  fat, carbs) for one dish or one meal.
- `day_screenshot` — a screenshot with the food totals for a whole day (daily total,
  "Today", "Всього", daily progress rings or bars), possibly with a list of the day's
  meals and the day's exercise.
- `activity_screenshot` — a screenshot of a workout or exercise with calories burned
  (gym, strength training, running, cycling, cardio, steps): an exercise entry in
  FatSecret/D4F, or a workout from Apple Health/Fitness, Google Fit, Samsung Health,
  Garmin, Strava, a smartwatch or a gym app.
- `menu_photo` — a restaurant/café menu or a dish card describing a dish: a menu page or
  board, or a delivery app (Glovo, Bolt Food, Wolt…) dish card with its name, ingredients,
  weight in grams, maybe price or kcal. It describes what is offered, not what someone
  logged in a calorie tracker (that is `meal_screenshot`).
- `other` — anything else (pets, memes, selfies, landscapes, unrelated screenshots).

A screenshot showing one meal's entry inside the day view counts as `day_screenshot` only
if the day's food totals are visible and prominent; otherwise `meal_screenshot`.
A list of food items under a single meal header with its own kcal ("Обід 959 ккал",
"Сніданок", "Lunch", "Śniadanie") is a `meal_screenshot`, even with no macros and no
day totals. When a food photo comes with an app screenshot, the screenshot is usually
that meal's entry.
A day view whose food totals are prominent stays `day_screenshot` even if it also lists
exercise; `activity_screenshot` is for screens that are mainly about the workout.
Return one entry per image.
