# Tools evaluation

Fixed queries against a frozen source snapshot measure tool retrieval contracts,
independently of LLM query selection, production chunking and business findings.
The existing fixtures and expected locations are unchanged.

```sh
python evals/run.py evaluate tools --output-dir reports/tools/new-run
```

See [Scrapy fixed queries](scrapy_v1/README.md). Known answer coverage does not
claim exhaustive resolution of every dynamic call or inheritance relation.
