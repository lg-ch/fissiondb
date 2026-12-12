/* Separate translation unit: frozen-anchor experiment and live-cell graph can
 * coexist in one library without exporting the same router symbols. */
#define fission_route_graph_create frozen_route_graph_create
#define fission_route_graph_backend frozen_route_graph_backend
#define fission_route_graph_free frozen_route_graph_free
#define fission_route_work_create frozen_route_work_create
#define fission_route_work_free frozen_route_work_free
#define fission_route_graph_add frozen_route_graph_add
#define fission_route_graph_repair frozen_route_graph_repair
#define fission_route_graph_query frozen_route_graph_query
#define fission_route_graph_exact frozen_route_graph_exact
#define fission_route_graph_bytes frozen_route_graph_bytes
#define fission_route_work_bytes frozen_route_work_bytes
#define fission_route_builder_bytes frozen_route_builder_bytes
#include "../ingest_graph/router.c"
