.. code-block:: bash

   # Install optional credential storage backends for imednet auth login
   pip install "imednet[keyring]"
   pip install "imednet[crypto]"

   # Install all tabular export dependencies
   pip install "imednet[export]"

   # Or install destination-specific extras
   pip install "imednet[duckdb]"
   pip install "imednet[mongodb]"
   pip install "imednet[neo4j]"
   pip install "imednet[snowflake]"
