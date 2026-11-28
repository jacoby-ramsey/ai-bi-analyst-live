# AI-Powered Business Intelligence Analyst

## Product goal

Build a web app that lets business users upload a CSV, ask a question in plain English, and get an answer backed by a SQL query they can inspect. The app displays the query results as a table, adds a chart when the data supports one, and summarizes the main finding. The project combines database design, business intelligence, and an LLM integration in a workflow that can be demonstrated in about five minutes.

**Target user** — A business professional who works with spreadsheet exports and wants to answer questions about sales, inventory, or another operational dataset without writing SQL.

**Example** — A retail analyst uploads a sales CSV and asks “Which five product categories generated the most revenue?” The app shows the proposed SQL. The analyst clicks **Run Query**, sees a ranked table and bar chart, and reads a short takeaway that names the leading category and its revenue.

## MVP scope

The class version is a single-user app with one saved, active CSV at a time. A successful new upload replaces the active dataset. Each question analyzes that dataset using its column names and types. The app supports filters, grouping, totals, averages, rankings, and time trends when the required fields are present.

| Feature | Required behavior | Acceptance criteria |
|---|---|---|
| **Upload and persist a CSV** | Accept a comma-separated file with a header row, import it into SQLite, and show the filename, row count, column types, and a preview. Keep the current dataset if an import fails. | Upload a valid CSV, restart the app, and see the same dataset. Upload an empty or malformed file and see a readable error while the earlier dataset is still available. |
| **Generate and preview SQL** | Take a plain-English question and send it with the active table schema to an LLM. Show the proposed SQLite query before execution. Ask for clarification when a required field or metric is missing or ambiguous. | The user can inspect SQL for a supported question. Asking about profit when the dataset has only revenue prompts a clarification or explains which information is missing. |
| **Execute and display results** | Run the previewed query only after the user clicks **Run Query**. Permit a single read-only query against the active dataset, cap displayed rows, and bound query runtime. Show a results table or a specific error or empty state. | The results match a hand-checked answer. A statement that tries to alter data is rejected. Changing the question or dataset clears the old query and results. |
| **Visualize and explain results** | Choose a bar chart for a category comparison or a line chart for a time trend. Show a table for other result shapes. Provide a one- or two-sentence takeaway derived from the returned values. | The chart labels and values match the results table. The takeaway names the relevant metric and matches the data. An empty result shows a clear message. |

## Interface and user flow

Use one Streamlit screen with two sections.

1. **Dataset** — Upload or replace a CSV, inspect its preview, and see which fields are available. If a replacement upload fails, keep showing the active dataset and display the upload error.
2. **Analysis** — Enter a question, click **Generate SQL**, review the query, then click **Run Query**. Show the results table, any supported chart, and the takeaway together. Keep query execution disabled until a valid preview exists.

## Technical design

| Component | Proposed implementation |
|---|---|
| **Interface** | Streamlit renders the dataset preview, question form, SQL preview, results table, and charts. Session state holds the current question and results. |
| **CSV import** | Python and pandas parse and validate the CSV. Store data in a fixed SQLite table with stable, unique column names. Preserve the original headers for display. Save the filename, row count, and schema with the dataset. Commit the replacement only after a successful import. |
| **SQL generation** | Python sends the question and active schema to the LLM API. Request either a SQLite query or a clarification. Store the API key in app configuration outside source control. Uploaded rows stay local during SQL generation. |
| **Query runner** | Validate the SQL as a single statement, allow access only to the active data table, and use a separate read-only SQLite connection with result and runtime limits. Pass the result rows and column names to the interface. |
| **Charts and takeaways** | Use Streamlit charting and simple Python rules to choose a chart from the result columns. Build the takeaway from the same result values using templates for rankings, totals, and time trends. |

The design supports four course complexity markers through coordinated UI components with shared state, persistent SQLite storage, an external LLM API, and data processing for CSV import, SQL validation, and chart selection.

## Build milestones

| Days | Deliverable | Checkpoint |
|---|---|---|
| **1–3** | Upload, import, preview, and persistence | Reopen a saved retail sales dataset after restarting the app. |
| **4–6** | Question input and SQL generation | Preview usable SQL for three questions with independently checked answers. |
| **7–10** | Read-only execution and results | Complete the journey from a CSV upload to a correct results table. |
| **11–13** | Charts and plain-English takeaways | Demonstrate a category comparison and a time trend from real query results. |
| **14–17** | Testing, instructions, and demo rehearsal | Test a second CSV, rehearse from a clean start, and verify hosting if the course requires it. |

If time gets tight, deliver the upload-to-results workflow, a bar chart, and one grounded takeaway. Add dataset history, CSV export, and saved questions as stretch features after the demo workflow passes.

## Final demo and definition of done

Use a retail sales CSV with date, product, category, and revenue columns. Verify three questions against known totals before the demo.

- **Comparison** — “Which category generated the most revenue?” Show the SQL preview, ranked results, bar chart, and leading category.
- **Trend** — “How did total revenue change by month?” Show months in chronological order and a line chart.
- **Clarification** — “What was our profit by category?” Use a dataset with no profit or cost field and show how the app responds.

The MVP is complete when those scenarios work from a fresh start, a second CSV can be imported and queried, failed uploads preserve the active dataset, and the README explains how to install dependencies, configure the API key, and start the app.
