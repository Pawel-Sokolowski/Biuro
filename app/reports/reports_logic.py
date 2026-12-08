import glob, json, os

content = open('scratch/out_reports_logic.py', encoding='utf-8').read()
print('znakow:', len(content))
print('zaslepka:', 'PLACEHOLDER' in content)
print('funkcja:', content.count('def annual_document_overage_invoice'))

payload = json.load(open('scratch/push_payload.json', encoding='utf-8'))
print('payload zgodny:', payload['app/reports/reports_logic.py'] == content)

# zapis do pliku, który posłuży jako treść commita
json.dump({'app/reports/reports_logic.py': content}, open('scratch/final_push.json','w',encoding='utf-8'), ensure_ascii=False)
print('gotowe')
