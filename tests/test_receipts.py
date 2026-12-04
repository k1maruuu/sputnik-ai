from app.agent.receipts import receipt_answer, render

def test_pending_approval_and_errors_are_not_success_claims():
    text=receipt_answer([('change_calendar_event',{'pending_approval':42}),('create_task',{'error':'Нет доступа'})])
    assert 'пока не изменено' in text and 'Не выполнено' in text



def test_render_children_and_shopping_no_technical_values():
    child_id='a'*32
    text=receipt_answer([('get_children',[{'id':child_id,'label':'Маша','grade':6}]),
        ('get_shopping_list',[{'id':6,'title':'Бананы','purchased':False},{'id':7,'title':'Хлеб','purchased':True}])])
    assert child_id not in text and 'Маша — 6 класс' in text
    assert 'Нужно купить:\n• Бананы' in text and 'Хлеб' not in text
    assert 'False' not in text and 'True' not in text and '6 Бананы' not in text


def test_purchase_batch_uses_active_count_not_history_count():
    text=render('shopping_batch',{'action':'buy','affected_count':4,'remaining_count':4,'unpurchased_count':0})
    assert 'Больше ничего покупать не нужно' in text and 'Осталось купить: 4' not in text


def test_fallback_does_not_expose_raw_tool_data():
    text=render('unknown_tool',{'id':888,'private_field':'secret-value'})
    assert '888' not in text and 'secret-value' not in text


def test_exercise_numbers_are_not_internal_ids():
    text=render('get_homework',[{'diary_id':17,'subject':'Математика','task':'Упражнение № 245'}])
    assert '№ 245' in text and '17' not in text


def test_disabled_diary_result_is_readable():
    assert 'Дневник не подключен' in render('get_homework',[{'source':'Дневник не подключен'}])


def test_legacy_notification_hides_only_generated_id():
    from app.domain.reporting import notification_text
    assert notification_text('🛰️ Поручение #23: Сделать № 245','task_reminder')=='🛰️ Поручение: Сделать № 245'
    assert notification_text('Мой заказ #23','family_message')=='Мой заказ #23'
