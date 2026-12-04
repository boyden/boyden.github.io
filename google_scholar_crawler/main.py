from scholarly import scholarly
from verified_proxy import VerifiedProxyGenerator
import logging
import json
from datetime import datetime
import os

logging.basicConfig(level=logging.INFO, format='%(levelname)s: %(message)s')
scholar_id = os.environ['GOOGLE_SCHOLAR_ID'].strip()
if not scholar_id:
    raise ValueError('GOOGLE_SCHOLAR_ID must not be empty')
pg = VerifiedProxyGenerator(scholar_id)
pg.FreeProxies()
# Explicitly use the verified pool for both routes. Otherwise scholarly creates
# a second pool using the broken upstream parser/checker.
scholarly.use_proxy(pg, pg)
scholarly.set_timeout(15)

author: dict = scholarly.search_author_id(scholar_id)
scholarly.fill(author, sections=['basics', 'indices', 'counts', 'publications'])
name = author['name']
author['updated'] = str(datetime.now())
author['publications'] = {v['author_pub_id']:v for v in author['publications']}
print(json.dumps(author, indent=2))
os.makedirs('results', exist_ok=True)
with open(f'results/gs_data.json', 'w') as outfile:
    json.dump(author, outfile, ensure_ascii=False)

shieldio_data = {
  "schemaVersion": 1,
  "label": "citations",
  "message": f"{author['citedby']}",
}
with open(f'results/gs_data_shieldsio.json', 'w') as outfile:
    json.dump(shieldio_data, outfile, ensure_ascii=False)
