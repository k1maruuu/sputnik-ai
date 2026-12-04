from app.agent.orchestrator import receipt_answer, render

def test_pending_approval_and_errors_are_not_success_claims():
    text=receipt_answer([('change_calendar_event',{'pending_approval':42}),('create_task',{'error':'Нет доступа'})])
    assert 'пока не изменено' in text and 'Не выполнено' in text



def test_render_children_and_shopping_no_technical_values():
    child_id='a'*32
    text=receipt_answer([('get_children',[{'id':child_id,'label':'Маша','grade':6}]),
        ('get_shopping_list',[{'id':6,'title':'Бананы','purchased':False},{'id':7,'title':'Хлеб','purchased':True}])])
    assert child_id not in text and 'Маша — 6 класс' in text
    assert 'Нужно купить:\n• Бананы' in text and 'Уже куплено:\n• Хлеб' in text
    assert 'False' not in text and 'True' not in text and '6 Бананы' not in text
