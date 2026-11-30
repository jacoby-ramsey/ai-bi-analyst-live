# Investigate this change

Feature specification for AI-BI Analyst · Streamlit and SQLite

## The experience

A manager sees June revenue rise 13.6%. Before revealing the breakdown, ask the room which mattered more for electronics sales: selling more monitors or getting a higher price per monitor? In three clicks, the audience can discover the answer and inspect the two sales records behind it.

The feature belongs beside a monthly trend chart. Its output is an interactive investigation that starts with a business question and ends with evidence a manager could use in a meeting.

## The three-click demo

| User action | What appears |
|---|---|
| **1. Investigate this change** under the monthly revenue chart | The latest two months are selected. A waterfall chart starts at May revenue of 52,300, adds each category’s gain or loss, and lands at June revenue of 59,400. Electronics contributes 3,200 of the 7,100 increase (45.1%). |
| **2. Select Electronics** in the chart or its companion selector | The app opens a product breakdown. Studio monitors account for the full electronics increase. A follow-up offers **Was it price or volume?** |
| **3. Select Was it price or volume?** | A two-bar comparison shows that selling 10 additional monitors accounts for about 3,147 of the gain. The change in average selling price accounts for about 53. An expandable **Show the evidence** panel contains the May and June rows and the calculation. |

Let the presenter switch the breakdown from Category to Region. May’s monitor sale is recorded in the West and June’s in Central. Someone investigating regional performance can see that difference immediately. These records support a company-wide volume comparison. Explaining why the regional mix changed would require additional evidence.

## Scope and controls

- Start with monthly sums of revenue or units from the active CSV in SQLite. Reuse the existing trend chart and read-only query runner. The retail demo must work locally in Demo mode.
- Offer the button when the app can recover the date field, additive metric, and active filters from an executed monthly trend with at least two distinct months. Carry this context explicitly when generating the query. If custom SQL cannot be mapped reliably, omit the action.
- Default to the two most recent displayed months and show both month names. Allow users to choose another pair in chronological order. Offer available categorical fields as breakdowns. Use Category by default when available.
- Keep the metric, months, and active filters visible. Selecting a category adds that filter to the product breakdown. A breadcrumb such as **All revenue › Electronics › Studio monitor** lets the user back up one level.
- Enable the price-and-volume follow-up for a single product when both periods have valid revenue and positive units. Include a chart selector or table control so the full demo also works with a keyboard.

## Calculation contract

| Output | Rule |
|---|---|
| Period change | Sum the selected metric within each month and its active filters. Subtract the earlier total from the later total. Divide the change by the earlier total for percentage growth when the earlier total is positive. |
| Group contribution | Group over the union of categories present in either period. For a group absent from one observed month, use zero for that side. Preserve blank categories in an “Unassigned” group. Every group’s change must sum to the headline change before rounding. |
| Contribution share | Divide a group’s signed change by the signed overall change. A group moving opposite the total offsets the change. Show its signed amount. When the overall change is zero, show gains and losses in absolute units and omit percentage shares. |
| Product price and volume | Calculate each month’s average selling price as total revenue divided by total units. Volume effect = change in units × earlier price. Price effect = later units × change in price. This convention assigns the price–volume interaction to price. Together the two effects equal the product’s revenue change. Round only for display. |

Use all matching records for totals. The existing result-preview limit applies to evidence displayed on screen. For a long breakdown, show the five largest absolute movements and combine the rest into a signed “Other” bar so the waterfall still reconciles. Include the matching row count with any capped evidence preview.

## Implementation in the current app

1. Carry a small investigation context with the executed trend result in Streamlit session state. Include dataset identity, metric, date column, filters, and chosen periods. Clear it when the source dataset or originating query changes.
2. Build the comparison queries from validated column names and bound filter values. Use SQL to compute totals and group deltas across the full filtered dataset. Compute price and volume effects from the resulting product totals.
3. Render the waterfall, product detail, and source rows with a common period and filter context. Generate the takeaway from calculated values using a sentence template. The numbers and evidence remain reproducible in local demo mode.
4. If a month has no matching observations, display “No observations for this month.” If required metric values are missing, identify the affected rows and suppress any decomposition that depends on them. A missing month and a measured total of zero are distinct states.

## Acceptance tests

| Scenario | Expected result |
|---|---|
| Retail sample, May to June, revenue by category | Headline change is +7,100 (+13.6%). Category changes are Electronics +3,200, Furniture +1,600, Office Supplies +1,400, and Accessories +900. The chart ends at 59,400. |
| Select Studio monitor and inspect the evidence | May has 68 units and 21,400 revenue. June has 78 units and 24,600 revenue. The two unrounded effects sum to 3,200. The evidence panel shows the matching product records. |
| Investigate a trend already filtered to West | The headline, breakdown, and evidence all honor West. The June Central monitor record is excluded. |
| A category disappears while another gains the same amount | Both movements appear, the overall change is zero, and the summary describes the offset without dividing by zero. |
| A product has zero baseline units or is new in June | Show its observed revenue contribution. Explain that two months with positive units are needed to separate price and volume. |
| Replace the dataset during an investigation | Clear the previous investigation and require a fresh trend result before drilling down. |

## Optional stretch goal: ask a follow-up in context

After opening Electronics, let the manager type “What about just the West?” Interpret that as a proposed filter on the current investigation. Show **Electronics · West · May vs June** for review, then rerun the same calculation. If the selected scope lacks a period of observations, show the gap. This gives the audience control over the live demo while keeping each answer tied to a visible calculation.
