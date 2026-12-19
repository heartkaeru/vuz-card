import pytest

from app.services.llm.card_intake import CollectCard, supplied_website
from app.services.llm.workflow_models import WorkflowError


@pytest.mark.parametrize("question,name,city", [
    ("Собери мне информацию об Уральском Лесотехническом университете в Екатеринбурге.",
     "Уральский Лесотехнический университет", "Екатеринбург"),
    ("Собери информацию о Томском политехническом университете в Томске.",
     "Томский политехнический университет", "Томск"),
    ("Создай карточку Казанского федерального университета в Казани.",
     "Казанский федеральный университет", "Казань"),
    ("Добавь карточку Московского колледжа связи в Москве.", "Московский колледж связи", "Москва"),
])
def test_institution_and_city_can_change_grammatical_case_without_changing_identity(question, name, city):
    assert supplied_website(CollectCard(name=name, city=city), question) == {
        "name": name, "city": city, "website": None,
    }


@pytest.mark.parametrize("question,name", [
    ("Собери информацию о Томском политехническом университете", "Омский политехнический университет"),
    ("Собери информацию об Уральском лесотехническом университете", "Уральский государственный лесотехнический университет"),
    ("Создай карточку БГУЭП", "БГУ"),
    ("Собери информацию о Северном техническом университете", "Северный экономический университет"),
    ("Создай карточку Колледж 12", "Колледж 13"),
])
def test_case_matching_cannot_add_words_replace_institutions_or_match_part_of_an_abbreviation(question, name):
    with pytest.raises(WorkflowError, match="chat_collection_name_required"):
        supplied_website(CollectCard(name=name), question)
